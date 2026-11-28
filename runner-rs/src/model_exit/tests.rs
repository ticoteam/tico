use super::*;
use rustls::pki_types::{pem::PemObject, CertificateDer, PrivateKeyDer};
use std::sync::Arc;
use tokio::sync::{mpsc, oneshot};

const SECRET: &str = "SYNTHETIC-ONLY-ON-THE-EXIT";
const ACCOUNT: &str = "synthetic-saved-account";
const TICKET: &str = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
const GRANT: &str = r#"{"tunnel_id":"tunnel","ticket":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}"#;

struct Seen {
    head: String,
    finish: oneshot::Sender<bool>,
    disconnected: oneshot::Receiver<()>,
}

async fn fake_provider() -> (reqwest::Client, mpsc::UnboundedReceiver<Seen>) {
    let ca = include_bytes!("../../tests/fixtures/model-exit-ca.pem");
    let leaf = include_bytes!("../../tests/fixtures/model-exit-server.pem");
    let crypto = Arc::new(rustls::crypto::ring::default_provider());
    let server = rustls::ServerConfig::builder_with_provider(crypto.clone())
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(
            vec![CertificateDer::from_pem_slice(leaf).unwrap()],
            PrivateKeyDer::from_pem_slice(leaf).unwrap(),
        )
        .unwrap();
    let mut roots = rustls::RootCertStore::empty();
    roots
        .add(CertificateDer::from_pem_slice(ca).unwrap())
        .unwrap();
    let tls = rustls::ClientConfig::builder_with_provider(crypto)
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_root_certificates(roots)
        .with_no_client_auth();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let client = http_builder(
        reqwest::Client::builder()
            .tls_backend_preconfigured(tls)
            .resolve(CLAUDE, addr)
            .resolve(CODEX, addr),
    )
    .build()
    .unwrap();
    let (sent, seen) = mpsc::unbounded_channel();
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server));
    tokio::spawn(async move {
        while let Ok((tcp, _)) = listener.accept().await {
            let (acceptor, sent) = (acceptor.clone(), sent.clone());
            tokio::spawn(async move {
                let mut tls = acceptor.accept(tcp).await.unwrap();
                let (head, rest) = read_head(&mut tls).await.unwrap();
                let mut body = [0; 2];
                body[..rest.len()].copy_from_slice(&rest);
                tls.read_exact(&mut body[rest.len()..]).await.unwrap();
                assert_eq!(&body, b"{}");
                let head = String::from_utf8(head).unwrap();
                let redirect = head.starts_with("POST /v1/messages/count_tokens?beta=true ");
                let (finish, finished) = oneshot::channel();
                let (gone, disconnected) = oneshot::channel();
                sent.send(Seen {
                    head,
                    finish,
                    disconnected,
                })
                .ok()
                .unwrap();
                if redirect {
                    tls.write_all(b"HTTP/1.1 307 Temporary Redirect\r\nLocation: https://chatgpt.com/backend-api/codex/responses\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").await.unwrap();
                    let _ = tls.shutdown().await;
                    return;
                }
                tls.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\nD\r\ndata: first\n\n\r\n").await.unwrap();
                let mut buf = [0];
                tokio::select! {
                    ended = finished => {
                        if ended == Ok(true) {
                            tls.write_all(b"0\r\n\r\n").await.unwrap();
                        }
                        let _ = tls.shutdown().await;
                    }
                    closed = tls.read(&mut buf) => {
                        assert!(!matches!(closed, Ok(n) if n > 0));
                        let _ = gone.send(());
                    }
                }
            });
        }
    });
    (client, seen)
}

type Peer = tokio_tungstenite::WebSocketStream<TcpStream>;

async fn exit_peer(http: &reqwest::Client, provider: Provider) -> (Peer, JoinHandle<()>) {
    let credential = match provider {
        Provider::Claude => r#"{"provider":"claude","access_token":"SYNTHETIC-ONLY-ON-THE-EXIT"}"#,
        Provider::Codex => {
            r#"{"provider":"codex","access_token":"SYNTHETIC-ONLY-ON-THE-EXIT","account_id":"synthetic-saved-account"}"#
        }
        Provider::Antigravity => r#"{"provider":"antigravity"}"#,
    };
    let (hub, seen) = crate::client::tests::serve(vec![(200, credential)]).await;
    let client = Client::new(&hub, "exit-runner-token", 3, 0).unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("ws://{}", listener.local_addr().unwrap());
    let http = http.clone();
    let exit = tokio::spawn(async move {
        let (ws, _) = tokio_tungstenite::connect_async(url).await.unwrap();
        serve_exit_with(&client, ws, "tunnel", TICKET, true, Some(&http)).await;
        let requests = seen.lock().unwrap();
        assert_eq!(requests.len(), 1);
        let req = requests[0].to_ascii_lowercase();
        assert!(req.starts_with("post /api/v2/runners/me/browser-exit/tunnels/redeem "));
        assert!(req.contains("authorization: bearer exit-runner-token\r\n"));
        assert!(req.contains(TICKET));
    });
    let (tcp, _) = listener.accept().await.unwrap();
    (tokio_tungstenite::accept_async(tcp).await.unwrap(), exit)
}

async fn body(tcp: &mut TcpStream, prefix: Vec<u8>, length: usize) -> Vec<u8> {
    assert!(prefix.len() <= length);
    let mut result = vec![0; length];
    result[..prefix.len()].copy_from_slice(&prefix);
    tcp.read_exact(&mut result[prefix.len()..]).await.unwrap();
    result
}

async fn route(http: &reqwest::Client, provider: Provider) -> (Local, JoinHandle<Vec<u8>>) {
    let (mut exit, exit_task) = exit_peer(http, provider).await;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let hub = format!("http://{}", listener.local_addr().unwrap());
    let local = start(
        Client::new(&hub, "turn-runner-token", 3, 0).unwrap(),
        "attempt".into(),
        7,
        provider,
        None,
    )
    .await
    .unwrap();
    let relay = tokio::spawn(async move {
        let (mut tcp, _) = listener.accept().await.unwrap();
        let (head, prefix) = read_head(&mut tcp).await.unwrap();
        let head = String::from_utf8(head).unwrap().to_ascii_lowercase();
        assert!(head.starts_with("post /api/v2/runners/me/browser-exit/tunnels "));
        assert!(head.contains("authorization: bearer turn-runner-token\r\n"));
        let length = head
            .lines()
            .find_map(|l| l.strip_prefix("content-length: "))
            .unwrap()
            .parse()
            .unwrap();
        let request: Value = serde_json::from_slice(&body(&mut tcp, prefix, length).await).unwrap();
        assert_eq!(
            request,
            json!({"kind": "model", "attempt_id": "attempt", "generation": 7})
        );
        tcp.write_all(
            format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{GRANT}",
                GRANT.len()
            )
            .as_bytes(),
        )
        .await
        .unwrap();
        drop(tcp);
        let (tcp, _) = listener.accept().await.unwrap();
        let mut bot = tokio_tungstenite::accept_async(tcp).await.unwrap();
        let mut captured = Vec::new();
        loop {
            let (frame, to) = tokio::select! {
                frame = bot.next() => (frame, &mut exit),
                frame = exit.next() => (frame, &mut bot),
            };
            match frame {
                Some(Ok(frame @ (Message::Binary(_) | Message::Text(_)))) => {
                    captured.extend_from_slice(&frame.clone().into_data());
                    if to.send(frame).await.is_err() {
                        break;
                    }
                }
                _ => break,
            }
        }
        drop(exit);
        drop(bot);
        exit_task.await.unwrap();
        captured
    });
    (local, relay)
}

async fn request(
    local: &Local,
    method: &str,
    path: &str,
    host: Option<&str>,
    extra: &str,
) -> TcpStream {
    let authority = local.url.strip_prefix("http://").unwrap();
    let mut tcp = TcpStream::connect(authority).await.unwrap();
    tcp.write_all(format!(
        "{method} {path} HTTP/1.1\r\nHost: {}\r\nAuthorization: Bearer {}\r\nContent-Length: 2\r\n{extra}\r\n{{}}",
        host.unwrap_or(authority), local.token,
    ).as_bytes()).await.unwrap();
    tcp
}

async fn reply(tcp: &mut TcpStream) -> String {
    let mut answer = String::new();
    tcp.read_to_string(&mut answer).await.unwrap();
    answer
}

async fn first_event(tcp: &mut TcpStream) -> String {
    let mut read = Vec::new();
    while !read.ends_with(b"data: first\n\n\r\n") {
        read.push(tcp.read_u8().await.unwrap());
    }
    String::from_utf8(read).unwrap()
}

fn only_exit_holds_credential(captured: Vec<u8>) {
    let text = String::from_utf8(captured).unwrap();
    for value in [
        SECRET,
        ACCOUNT,
        "exit-runner-token",
        "tico-relay-",
        "untrusted-account",
        "untrusted-key",
    ] {
        assert!(!text.contains(value));
    }
}

#[tokio::test]
async fn model_exit_count_tokens_failure_keeps_a_complete_messages_auth_rejection() {
    let local = Local::test_handle();
    record_refusal(
        local.transport.request("/v1/messages/count_tokens"),
        UNAVAILABLE,
    );
    assert!(!local.transport_failed());

    let older = local.transport.request("/v1/messages").unwrap();
    record_refusal(
        local.transport.request("/v1/messages"),
        "model_exit_offline",
    );
    assert!(local.transport_failed());
    let retry = local.transport.request("/v1/messages?beta=true");
    let replies = [
        b"HTTP/1.1 401 Unauthorized\r\nTransfer-Encoding: chunked\r\n\r\n".as_slice(),
        b"1F\r\n{\"type\":\"authentication_error\"}\r\n",
        END_CHUNKS,
    ];
    let mut wire = Vec::new();
    relay_response(&mut wire, response_frames(replies), retry)
        .await
        .unwrap();
    older.settle(true);
    assert!(!local.transport_failed());
    let response = std::str::from_utf8(&wire).unwrap();
    assert!(response.starts_with("HTTP/1.1 401"));
    assert!(crate::hosts::is_auth_rejected(response));
}

#[tokio::test]
async fn model_exit_count_tokens_success_keeps_a_truncated_messages_failure() {
    let local = Local::test_handle();
    let head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n";
    relay_response(
        tokio::io::sink(),
        response_frames([head.as_slice(), b"D\r\ndata: first\n\n\r\n"]),
        local.transport.request("/v1/messages"),
    )
    .await
    .unwrap();
    relay_response(
        tokio::io::sink(),
        response_frames([
            head.as_slice(),
            b"12\r\n{\"input_tokens\":1}\r\n",
            END_CHUNKS,
        ]),
        local
            .transport
            .request("/v1/messages/count_tokens?beta=true"),
    )
    .await
    .unwrap();
    assert!(local.transport_failed());
}

fn response_frames<const N: usize>(
    chunks: [&'static [u8]; N],
) -> impl Stream<Item = Result<Message, WsError>> + Unpin {
    futures_util::stream::iter(chunks.map(|chunk| Ok(Message::Binary(Bytes::from_static(chunk)))))
}

#[tokio::test]
async fn model_exit_swaps_headers_and_streams_only_completed_responses() {
    tokio::time::timeout(Duration::from_secs(20), async {
        let (http, mut seen) = fake_provider().await;
        let (local, relay) = route(&http, Provider::Codex).await;
        let path = "/backend-api/codex/responses";
        for (method, path, host, extra) in [
            ("GET", path, None, ""),
            ("POST", "/backend-api/codex/accounts", None, ""),
            ("POST", path, Some(CODEX), ""),
            ("POST", path, None, "Transfer-Encoding: chunked\r\n"),
            ("POST", path, None, "Content-Encoding: gzip\r\n"),
            ("POST", path, None, "Content-Length: 2\r\n"),
        ] {
            let answer = reply(&mut request(&local, method, path, host, extra).await).await;
            assert!(answer.starts_with("HTTP/1.1 400") && answer.contains(BAD_REQUEST));
        }
        let mut a = request(&local, "POST", path, None,
            "ChatGPT-Account-Id: untrusted-account\r\nX-Api-Key: untrusted-key\r\nContent-Type: application/json\r\n").await;
        let request = seen.recv().await.unwrap();
        assert!(request.head.starts_with("POST /backend-api/codex/responses HTTP/1.1"));
        assert!(request.head.contains(&format!("\r\nauthorization: Bearer {SECRET}\r\n")));
        assert!(request.head.contains(&format!("\r\nchatgpt-account-id: {ACCOUNT}\r\n")));
        assert!(!request.head.to_ascii_lowercase().contains("x-api-key"));
        assert!(first_event(&mut a).await.contains("Content-Type: text/event-stream"));
        assert!(request.head.contains("\r\ncontent-type: application/json"));
        request.finish.send(true).unwrap();
        assert_eq!(reply(&mut a).await, "0\r\n\r\n");
        assert!(!local.transport_failed());
        only_exit_holds_credential(relay.await.unwrap());

        for cancel in [true, false] {
            let (local, relay) = route(&http, Provider::Claude).await;
            let mut a = self::request(&local, "POST", "/v1/messages?beta=true", None,
                "Anthropic-Version: 2023-06-01\r\nAnthropic-Beta: oauth-2025-04-20\r\n").await;
            let request = seen.recv().await.unwrap();
            assert!(request.head.starts_with("POST /v1/messages?beta=true HTTP/1.1"));
            assert!(request.head.contains(&format!("\r\nauthorization: Bearer {SECRET}\r\n")));
            assert!(request.head.contains("\r\nanthropic-version: 2023-06-01\r\n"));
            assert!(request.head.contains("\r\nanthropic-beta: oauth-2025-04-20\r\n"));
            assert!(!request.head.contains("chatgpt-account-id"));
            assert!(first_event(&mut a).await.starts_with("HTTP/1.1 200"));
            if cancel {
                drop(a);
                request.disconnected.await.unwrap();
            } else {
                request.finish.send(false).unwrap();
                assert_eq!(reply(&mut a).await, "");
                assert!(local.transport_failed());
            }
            only_exit_holds_credential(relay.await.unwrap());
        }

        let (local, relay) = route(&http, Provider::Claude).await;
        let mut a = self::request(&local, "POST", "/v1/messages/count_tokens?beta=true", None, "").await;
        let response = reply(&mut a).await;
        assert!(response.starts_with("HTTP/1.1 502") && response.contains("model_exit_redirect"));
        assert!(seen.recv().await.unwrap().head.starts_with("POST /v1/messages/count_tokens?beta=true "));
        only_exit_holds_credential(relay.await.unwrap());
        assert!(seen.try_recv().is_err(), "the provider's redirect was followed");
    }).await.unwrap();
}

#[test]
fn claude_message_targets_allow_only_the_exact_beta_query() {
    let client = http_builder(crate::tls::http_builder()).build().unwrap();
    let credential = Credential {
        provider: "claude".into(),
        access_token: SECRET.into(),
        account_id: None,
    };
    for path in ["/v1/messages", "/v1/messages/count_tokens"] {
        for query in [
            "",
            "?beta=true",
            "?beta=false",
            "?beta=true&extra=1",
            "?beta=%74rue",
            "?",
        ] {
            let head =
                format!("POST {path}{query} HTTP/1.1\r\nHost: {CLAUDE}\r\nContent-Length: 2");
            let wire = format!("{head}\r\n\r\n{{}}").into_bytes();
            if query.is_empty() || query == "?beta=true" {
                let local = Request::parse(head.as_bytes(), Provider::Claude, CLAUDE).unwrap();
                let mut canonical = local.canonical_head(Provider::Claude);
                canonical.extend_from_slice(b"{}");
                let upstream = upstream_request(&client, &credential, canonical.into()).unwrap();
                assert_eq!(
                    upstream.url().as_str(),
                    format!("https://{CLAUDE}{path}{query}")
                );
            } else {
                assert!(Request::parse(head.as_bytes(), Provider::Claude, CLAUDE).is_none());
                assert_eq!(
                    upstream_request(&client, &credential, wire.into()).unwrap_err(),
                    BAD_REQUEST
                );
            }
        }
    }
    assert!(Provider::Codex
        .url("/backend-api/codex/responses?beta=true")
        .is_none());
}

#[test]
fn request_with_content_encoding_is_rejected_before_forwarding() {
    let head =
        format!("POST /backend-api/codex/responses HTTP/1.1\r\nHost: {CODEX}\r\nContent-Length: 2");
    assert!(Request::parse(head.as_bytes(), Provider::Codex, CODEX).is_some());
    let encoded = format!("{head}\r\nCoNtEnT-EnCoDiNg: gzip");
    assert!(Request::parse(encoded.as_bytes(), Provider::Codex, CODEX).is_none());
}

#[tokio::test]
async fn model_exit_caps_the_body_at_32_mib_including_on_the_wire() {
    let limit: usize = 32 * 1024 * 1024;
    for length in [limit, limit + 1] {
        let head =
            format!("POST /v1/messages HTTP/1.1\r\nHost: {CLAUDE}\r\nContent-Length: {length}");
        assert_eq!(
            Request::parse(head.as_bytes(), Provider::Claude, CLAUDE).is_some(),
            length == limit
        );
    }
    let head = format!(
        "POST /v1/messages HTTP/1.1\r\nHost: {CLAUDE}\r\nContent-Length: {limit}\r\nx-pad: "
    );
    let head = format!("{head}{}\r\n\r\n", "x".repeat(HEAD_BYTES - head.len()));
    let head = Bytes::from(head);
    let bytes = Bytes::from(vec![0; FRAME]);
    for extra in [0, 1] {
        let frames = std::iter::once(head.clone())
            .chain(std::iter::repeat_n(bytes.clone(), limit / FRAME))
            .chain([Bytes::from(vec![0; extra]), Bytes::new()]);
        let mut ws = futures_util::stream::iter(frames.map(|b| Ok(Message::Binary(b))));
        let result = read_wire(&mut ws, Provider::Claude, &BODY_BUDGET).await;
        if extra == 0 {
            assert_eq!(result.unwrap().len(), HEAD_BYTES + 4 + limit);
        } else {
            assert_eq!(result.unwrap_err(), BAD_REQUEST);
        }
    }
}

#[tokio::test(start_paused = true)]
async fn model_exit_body_budget_refuses_when_full_and_releases_with_the_upload() {
    static BUDGET: Semaphore = Semaphore::const_new(2);
    let occupied = reserve_body(&BUDGET, 1).await.unwrap();
    let head = Bytes::from(format!(
        "POST /v1/messages HTTP/1.1\r\nHost: {CLAUDE}\r\nContent-Length: 1025\r\n\r\n"
    ));
    let mut blocked =
        futures_util::stream::iter(std::iter::once(Ok(Message::Binary(head.clone()))).chain(
            std::iter::from_fn(|| panic!("body read before budget reservation")),
        ));
    assert_eq!(
        read_wire(&mut blocked, Provider::Claude, &BUDGET)
            .await
            .unwrap_err(),
        BUSY
    );
    drop(occupied);
    let mut ready = futures_util::stream::iter(
        [head, Bytes::from(vec![0; 1025]), Bytes::new()].map(|b| Ok(Message::Binary(b))),
    );
    let wire = read_wire(&mut ready, Provider::Claude, &BUDGET)
        .await
        .unwrap();
    let upload = wire.slice(wire.len() - 1025..);
    drop(wire);
    assert_eq!(BUDGET.available_permits(), 0);
    drop(upload);
    assert_eq!(BUDGET.available_permits(), 2);
}

#[test]
fn only_allowed_provider_response_headers_are_forwarded() {
    let allowed = [
        ("retry-after", "60"),
        ("x-should-retry", "true"),
        ("request-id", "req-claude"),
        ("anthropic-ratelimit-unified-status", "rejected"),
        ("x-codex-primary-used-percent", "100"),
        ("x-codex-turn-state", "turn-state"),
        ("x-request-id", "req-codex"),
        ("openai-request-id", "req-openai"),
        ("x-openai-request-id", "req-x-openai"),
    ];
    let refused = [
        ("anthropic-ratelimit-requests-limit", "100"),
        ("openai-organization", "org-synthetic"),
        ("set-cookie", "session=private"),
        ("content-length", "17"),
    ];
    let mut headers = HeaderMap::new();
    for (name, value) in allowed.into_iter().chain(refused) {
        headers.insert(name, HeaderValue::from_static(value));
    }
    let head = response_head(reqwest::StatusCode::TOO_MANY_REQUESTS, &headers);
    for (name, value) in allowed {
        assert!(head.contains(&format!("\r\n{name}: {value}\r\n")));
    }
    for (name, _) in refused {
        assert!(!head.contains(&format!("\r\n{name}:")));
    }
}

#[tokio::test]
async fn model_open_skips_ping_and_pong_before_acknowledgment() {
    let mut ws = futures_util::stream::iter([
        Ok(Message::Ping(Bytes::new())),
        Ok(Message::Pong(Bytes::new())),
        Ok(Message::Text(r#"{"ok":true}"#.into())),
        Ok(Message::Binary(Bytes::from_static(b"response"))),
    ]);
    assert_eq!(confirm_open(&mut ws).await, Ok(()));
    assert_eq!(
        ws.next().await.unwrap().unwrap().into_data(),
        b"response"[..]
    );
}

#[tokio::test]
async fn model_exit_rechecks_wire_authority_path_method_and_framing_at_the_exit() {
    tokio::time::timeout(Duration::from_secs(10), async {
        let (http, mut seen) = fake_provider().await;
        for (method, path, host, extra) in [
            ("GET", "/v1/messages", CLAUDE, ""),
            ("POST", "/v1/other", CLAUDE, ""),
            ("POST", "https://api.anthropic.com/v1/messages", CLAUDE, ""),
            ("POST", "/v1/messages", CODEX, ""),
            (
                "POST",
                "/v1/messages",
                CLAUDE,
                "Transfer-Encoding: chunked\r\n",
            ),
            ("POST", "/v1/messages", CLAUDE, "Content-Length: 2\r\n"),
        ] {
            let (mut peer, exit) = exit_peer(&http, Provider::Claude).await;
            assert_eq!(
                peer.next().await.unwrap().unwrap().into_text().unwrap(),
                r#"{"ok":true}"#
            );
            let raw = format!(
                "{method} {path} HTTP/1.1\r\nHost: {host}\r\nContent-Length: 2\r\n{extra}\r\n{{}}"
            );
            peer.send(Message::Binary(raw.into_bytes().into()))
                .await
                .unwrap();
            peer.send(Message::Binary(Vec::new().into())).await.unwrap();
            let status = peer.next().await.unwrap().unwrap().into_text().unwrap();
            assert_eq!(refusal(&status), BAD_REQUEST);
            exit.await.unwrap();
        }
        assert!(seen.try_recv().is_err());
    })
    .await
    .unwrap();
}

#[test]
fn model_exit_replaces_credentials_only_in_the_provider_request() {
    let address = "127.0.0.1:5555";
    let head = format!(
        "POST /backend-api/codex/responses HTTP/1.1\r\nHost: {address}\r\nContent-Length: 2\r\nAuthorization: Bearer placeholder\r\nChatGPT-Account-ID: placeholder\r\nX-Api-Key: placeholder\r\nAccept: text/event-stream\r\nX-Codex-Turn-State: turn-state"
    );
    let req = Request::parse(head.as_bytes(), Provider::Codex, address).unwrap();
    assert!(Request::parse(head.as_bytes(), Provider::Codex, CODEX).is_none());
    let mut wire = req.canonical_head(Provider::Codex);
    wire.extend_from_slice(b"{}");
    assert!(!String::from_utf8_lossy(&wire).contains("placeholder"));
    let credential = Credential {
        provider: "codex".into(),
        access_token: SECRET.into(),
        account_id: Some(ACCOUNT.into()),
    };
    let client = http_builder(crate::tls::http_builder()).build().unwrap();
    let provider = upstream_request(&client, &credential, wire.clone().into()).unwrap();
    assert_eq!(
        provider.url().as_str(),
        "https://chatgpt.com/backend-api/codex/responses"
    );
    assert_eq!(
        provider.headers()["authorization"],
        format!("Bearer {SECRET}")
    );
    assert_eq!(provider.headers()["chatgpt-account-id"], ACCOUNT);
    assert_eq!(provider.headers()["x-codex-turn-state"], "turn-state");
    assert_eq!(provider.headers()["accept"], "text/event-stream");
    assert!(!provider.headers().contains_key("x-api-key"));
    assert_eq!(provider.body().unwrap().as_bytes(), Some(b"{}".as_slice()));
    let mut extra = wire;
    extra.extend(b"extra");
    assert_eq!(
        upstream_request(&client, &credential, extra.into()).unwrap_err(),
        BAD_REQUEST
    );
}

#[test]
fn codex_exit_tracks_inference_and_compaction_but_refuses_all_other_requests() {
    let authority = "127.0.0.1:123";
    let transport = ModelTransport::default();
    for (method, path) in [
        ("POST", "/backend-api/codex/responses"),
        ("POST", "/backend-api/codex/responses/compact"),
        ("POST", "/backend-api/codex/responses?other=true"),
        ("GET", "/backend-api/codex/responses"),
        ("GET", "/backend-api/codex/models"),
        ("GET", "/backend-api/wham/usage"),
        ("POST", "/oauth/token"),
    ] {
        let head = format!("{method} {path} HTTP/1.1\r\nHost: {authority}\r\nContent-Length: 0");
        let checked = Request::parse(head.as_bytes(), Provider::Codex, authority);
        let allowed =
            method == "POST" && (path.ends_with("/responses") || path.ends_with("/compact"));
        assert_eq!(checked.is_some(), allowed, "{method} {path}");
        if let Some(request) = checked {
            assert_eq!(request.upstream, format!("https://chatgpt.com{path}"));
            record_refusal(transport.request(request.path), "model_exit_offline");
            assert!(transport.0.lock().unwrap().failed);
        }
    }
    let jwt = codex_token("relay-only-nonce");
    assert_eq!(jwt.split('.').count(), 3);
    use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine as _};
    let claims = URL_SAFE_NO_PAD
        .decode(jwt.split('.').nth(1).unwrap())
        .unwrap();
    let claims: serde_json::Value = serde_json::from_slice(&claims).unwrap();
    assert_eq!(claims["nonce"], "relay-only-nonce");
}

fn proxy_auth(local: &Local) -> String {
    use base64::{engine::general_purpose::STANDARD, Engine as _};
    format!(
        "Proxy-Authorization: Basic {}\r\n",
        STANDARD.encode(format!("tico:{}", local.token))
    )
}

async fn proxy_request(local: &Local, head: &str) -> TcpStream {
    let mut tcp = TcpStream::connect(local.url.strip_prefix("http://").unwrap())
        .await
        .unwrap();
    tcp.write_all(head.as_bytes()).await.unwrap();
    tcp
}

async fn established(tcp: &mut TcpStream) {
    let mut read = Vec::new();
    while !read.ends_with(b"\r\n\r\n") {
        read.push(tcp.read_u8().await.unwrap());
    }
    assert_eq!(read, b"HTTP/1.1 200 Connection established\r\n\r\n");
}

/// A stand-in for a Google host the exit dials (agy::TEST_DIAL): it says what it was sent first, then echoes.
async fn fake_google() -> (std::net::SocketAddr, oneshot::Receiver<Vec<u8>>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let (sent, seen) = oneshot::channel();
    tokio::spawn(async move {
        let (mut tcp, _) = listener.accept().await.unwrap();
        let mut first = [0; 11];
        tcp.read_exact(&mut first).await.unwrap();
        tcp.write_all(b"server-hello").await.unwrap();
        let _ = sent.send(first.to_vec());
    });
    (addr, seen)
}

#[tokio::test]
async fn antigravity_connections_to_google_leave_from_the_exit_with_no_credential() {
    let (google, seen) = fake_google().await;
    *agy::TEST_DIAL.lock().unwrap() = Some(google);
    let (http, _) = fake_provider().await;
    let (local, relay) = route(&http, Provider::Antigravity).await;
    assert!(local.proxy_url().starts_with("http://tico:tico-relay-"));
    let mut tcp = proxy_request(
        &local,
        &format!(
            "CONNECT daily-cloudcode-pa.googleapis.com:443 HTTP/1.1\r\nHost: daily-cloudcode-pa.googleapis.com:443\r\n{}\r\n",
            proxy_auth(&local)
        ),
    )
    .await;
    established(&mut tcp).await;
    tcp.write_all(b"client-tls!").await.unwrap();
    let mut answer = [0; 12];
    tcp.read_exact(&mut answer).await.unwrap();
    assert_eq!(&answer, b"server-hello");
    // The exit dialled the host the turn named and moved agy's bytes untouched: no proxy header, no token.
    assert_eq!(seen.await.unwrap(), b"client-tls!");
    drop(tcp);
    let captured = String::from_utf8_lossy(&relay.await.unwrap()).into_owned();
    assert!(captured.contains("daily-cloudcode-pa.googleapis.com:443"));
    assert!(!captured.contains(&local.token));
    assert!(!captured
        .to_ascii_lowercase()
        .contains("proxy-authorization"));
    assert!(!local.transport_failed());
}

#[tokio::test]
async fn an_antigravity_exit_dials_only_google_on_443() {
    let (http, _) = fake_provider().await;
    for target in [
        "hub.tico.example:443",
        "oauth2.googleapis.com:80",
        "142.250.0.1:443",
    ] {
        let (mut exit, task) = exit_peer(&http, Provider::Antigravity).await;
        assert_eq!(
            exit.next().await.unwrap().unwrap(),
            Message::Text(r#"{"ok":true}"#.into())
        );
        exit.send(Message::Binary(target.as_bytes().to_vec().into()))
            .await
            .unwrap();
        let Some(Ok(Message::Text(text))) = exit.next().await else {
            panic!("{target}: no refusal");
        };
        assert_eq!(refusal(&text), BAD_REQUEST, "{target}");
        drop(exit);
        task.await.unwrap();
    }
}

#[tokio::test]
async fn the_antigravity_proxy_asks_the_hub_only_for_google_and_only_for_its_turn() {
    // A hub that must never be asked: nothing here goes through the exit.
    let hub = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", hub.local_addr().unwrap());
    let local = start(
        Client::new(&url, "turn-runner-token", 3, 0).unwrap(),
        "attempt".into(),
        7,
        Provider::Antigravity,
        None,
    )
    .await
    .unwrap();
    let site = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let site_addr = site.local_addr().unwrap();
    tokio::spawn(async move {
        let (mut tcp, _) = site.accept().await.unwrap();
        let mut ping = [0; 4];
        tcp.read_exact(&mut ping).await.unwrap();
        tcp.write_all(b"pong").await.unwrap();
    });
    // Another host (an MCP server, a page a tool reads) is dialled from this computer, as without the proxy.
    let mut tcp = proxy_request(
        &local,
        &format!(
            "CONNECT {site_addr} HTTP/1.1\r\nHost: {site_addr}\r\n{}\r\n",
            proxy_auth(&local)
        ),
    )
    .await;
    established(&mut tcp).await;
    tcp.write_all(b"ping").await.unwrap();
    let mut pong = [0; 4];
    tcp.read_exact(&mut pong).await.unwrap();
    assert_eq!(&pong, b"pong");
    // Without the turn's token, or for Google anywhere but its TLS port, the proxy refuses at once.
    for (head, status) in [
        ("CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\nHost: oauth2.googleapis.com:443\r\n\r\n".to_string(), "407"),
        (
            format!("CONNECT oauth2.googleapis.com:80 HTTP/1.1\r\nHost: oauth2.googleapis.com:80\r\n{}\r\n", proxy_auth(&local)),
            "403",
        ),
        (
            format!("GET http://www.googleapis.com/ HTTP/1.1\r\nHost: www.googleapis.com\r\n{}\r\n", proxy_auth(&local)),
            "403",
        ),
    ] {
        let mut tcp = proxy_request(&local, &head).await;
        let answer = reply(&mut tcp).await;
        assert!(answer.starts_with(&format!("HTTP/1.1 {status} ")), "{head}: {answer}");
    }
    assert!(
        tokio::time::timeout(Duration::from_millis(200), hub.accept())
            .await
            .is_err()
    );
    assert!(!local.transport_failed());
}

#[tokio::test]
async fn an_antigravity_connection_the_exit_refuses_fails_the_transport() {
    // A hub that refuses the tunnel: agy is told 502 and the turn knows its exit failed (execute.rs).
    let (hub, _) = crate::client::tests::serve(vec![(
        409,
        r#"{"error":{"code":"model_exit_offline","detail":"offline"}}"#,
    )])
    .await;
    let local = start(
        Client::new(&hub, "turn-runner-token", 3, 0).unwrap(),
        "attempt".into(),
        7,
        Provider::Antigravity,
        None,
    )
    .await
    .unwrap();
    let mut tcp = proxy_request(
        &local,
        &format!("CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\nHost: oauth2.googleapis.com:443\r\n{}\r\n", proxy_auth(&local)),
    )
    .await;
    let answer = reply(&mut tcp).await;
    assert!(answer.starts_with("HTTP/1.1 502 "), "{answer}");
    assert!(answer.contains("model_exit_offline"), "{answer}");
    assert!(local.transport_failed());
}
