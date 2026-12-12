//! Test scaffolding shared across the crate's tests: a stand-in HTTP server, a scratch folder removed when dropped,
//! and fake executables.

use std::future::Future;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::Value;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

/// A new empty folder under the system temp folder, named `<prefix>-<random>`, left in place for the test.
pub(crate) fn temp(prefix: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("{prefix}-{}", uuid::Uuid::new_v4().simple()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// A scratch folder (`temp`, canonicalized) removed with everything in it when dropped.
pub(crate) struct TempDir(pub(crate) PathBuf);

impl TempDir {
    pub(crate) fn new(prefix: &str) -> TempDir {
        TempDir(temp(prefix).canonicalize().unwrap())
    }

    /// `temp(prefix)` as made, not canonicalized: removed when the guard drops.
    pub(crate) fn at(prefix: &str) -> TempDir {
        TempDir(temp(prefix))
    }
}

impl std::ops::Deref for TempDir {
    type Target = Path;

    fn deref(&self) -> &Path {
        &self.0
    }
}

impl AsRef<Path> for TempDir {
    fn as_ref(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// A runner registered with the server at `url` in a new `temp(prefix)` folder, its projects and state inside, and
/// that folder. `registration`'s fields are added to its registration file (token "t", runner "r1").
pub(crate) fn runner_at(
    url: &str,
    prefix: &str,
    registration: Value,
) -> (crate::runner::Runner, PathBuf) {
    let dir = temp(prefix);
    std::fs::create_dir_all(dir.join("projects")).unwrap();
    let mut data = serde_json::json!({"url": url, "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")});
    data.as_object_mut()
        .unwrap()
        .extend(registration.as_object().unwrap().clone());
    let path = dir.join("runner.json");
    std::fs::write(&path, data.to_string()).unwrap();
    let config = crate::config::Config::load(&path).unwrap();
    let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
    let state = crate::state::State::open(&dir.join("state")).unwrap();
    (crate::runner::Runner::new(config, client, state), dir)
}

/// Writes `body` to `path` as an executable script for a test to run. A child `cp` writes the file, so this
/// process never holds it open for writing: a thread forking at that moment would carry the descriptor into
/// its child, and running the script would fail with ETXTBSY ("Text file busy") until that child execs.
pub(crate) fn write_script(path: &Path, body: &str) {
    use std::os::unix::fs::PermissionsExt;
    let source = PathBuf::from(format!("{}.src", path.display()));
    std::fs::write(&source, body).unwrap();
    assert!(std::process::Command::new("cp")
        .arg(&source)
        .arg(path)
        .status()
        .unwrap()
        .success());
    std::fs::remove_file(&source).unwrap();
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
}

/// One HTTP/1.1 request as a stand-in server read it.
pub(crate) struct Request {
    /// The request line and headers, without the blank line after them.
    pub(crate) head: String,
    pub(crate) body: Vec<u8>,
}

impl Request {
    /// The whole request as text: head, blank line, body.
    pub(crate) fn raw(&self) -> String {
        format!("{}\r\n\r\n{}", self.head, self.text())
    }

    pub(crate) fn method(&self) -> &str {
        self.head.split_whitespace().next().unwrap_or_default()
    }

    /// The request target, query included.
    pub(crate) fn target(&self) -> &str {
        self.head.split_whitespace().nth(1).unwrap_or_default()
    }

    /// The request target without its query.
    pub(crate) fn path(&self) -> &str {
        self.target().split('?').next().unwrap_or_default()
    }

    /// "METHOD /target".
    pub(crate) fn line(&self) -> String {
        format!("{} {}", self.method(), self.target())
    }

    pub(crate) fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }

    /// The body as JSON, or null when it is not JSON.
    pub(crate) fn json(&self) -> Value {
        serde_json::from_slice(&self.body).unwrap_or(Value::Null)
    }
}

/// Reads one request from `sock`: its head, then as many body bytes as its Content-Length says. `pending` holds
/// bytes read past the previous request on a kept-alive connection, and keeps those past this one. None when the
/// connection ends before the whole request.
pub(crate) async fn read_request_after<S: AsyncRead + Unpin>(
    sock: &mut S,
    pending: &mut Vec<u8>,
) -> Option<Request> {
    let mut buf = vec![0u8; 65536];
    let end = loop {
        if let Some(at) = pending.windows(4).position(|w| w == b"\r\n\r\n") {
            break at;
        }
        match sock.read(&mut buf).await {
            Ok(0) | Err(_) => return None,
            Ok(n) => pending.extend_from_slice(&buf[..n]),
        }
    };
    let head = String::from_utf8_lossy(&pending[..end]).into_owned();
    let length = head
        .lines()
        .find_map(|l| {
            let (key, value) = l.split_once(':')?;
            key.trim()
                .eq_ignore_ascii_case("content-length")
                .then(|| value.trim().parse::<usize>().unwrap_or(0))
        })
        .unwrap_or(0);
    let stop = end + 4 + length;
    while pending.len() < stop {
        match sock.read(&mut buf).await {
            Ok(0) | Err(_) => return None,
            Ok(n) => pending.extend_from_slice(&buf[..n]),
        }
    }
    let body = pending[end + 4..stop].to_vec();
    pending.drain(..stop);
    Some(Request { head, body })
}

/// `read_request_after` on a fresh connection.
pub(crate) async fn read_request<S: AsyncRead + Unpin>(sock: &mut S) -> Option<Request> {
    read_request_after(sock, &mut Vec::new()).await
}

/// A whole HTTP/1.1 answer with a JSON `body`, closing the connection after it.
pub(crate) fn response(status: u16, body: &str) -> String {
    format!(
        "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    )
}

/// Writes `response(status, body)` to `sock` and shuts it down, ignoring a peer that already left. Status 0 shuts
/// it down without an answer.
pub(crate) async fn respond<S: AsyncWrite + Unpin>(sock: &mut S, status: u16, body: &str) {
    if status != 0 {
        let _ = sock.write_all(response(status, body).as_bytes()).await;
    }
    let _ = sock.shutdown().await;
}

/// Each request a stand-in server read, as its raw text.
pub(crate) type Seen = Arc<Mutex<Vec<String>>>;

async fn listen() -> (tokio::net::TcpListener, String) {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    (listener, url)
}

/// A stand-in server taking one connection at a time, each request answered `answer(request)`: its URL and what
/// it read.
pub(crate) async fn serve(
    mut answer: impl FnMut(&Request) -> (u16, String) + Send + 'static,
) -> (String, Seen) {
    let (listener, url) = listen().await;
    let seen = Seen::default();
    let kept = seen.clone();
    tokio::spawn(async move {
        while let Ok((mut sock, _)) = listener.accept().await {
            let Some(request) = read_request(&mut sock).await else {
                continue;
            };
            let (status, body) = answer(&request);
            kept.lock().unwrap().push(request.raw());
            respond(&mut sock, status, &body).await;
        }
    });
    (url, seen)
}

/// A stand-in server answering `replies` in order, one connection each, then closing.
pub(crate) async fn serve_replies(replies: Vec<(u16, String)>) -> (String, Seen) {
    let (listener, url) = listen().await;
    let seen = Seen::default();
    let kept = seen.clone();
    tokio::spawn(async move {
        for (status, body) in replies {
            let Ok((mut sock, _)) = listener.accept().await else {
                return;
            };
            let request = read_request(&mut sock).await;
            kept.lock()
                .unwrap()
                .push(request.map(|r| r.raw()).unwrap_or_default());
            respond(&mut sock, status, &body).await;
        }
    });
    (url, seen)
}

/// A stand-in server answering every connection at once on its own task, with `answer(request)` (which may wait):
/// its URL and the server's task.
pub(crate) async fn serve_each<F>(
    answer: impl Fn(Request) -> F + Send + Sync + 'static,
) -> (String, tokio::task::JoinHandle<()>)
where
    F: Future<Output = (u16, String)> + Send + 'static,
{
    let (listener, url) = listen().await;
    let answer = Arc::new(answer);
    let task = tokio::spawn(async move {
        while let Ok((mut sock, _)) = listener.accept().await {
            let answer = answer.clone();
            tokio::spawn(async move {
                let Some(request) = read_request(&mut sock).await else {
                    return;
                };
                let (status, body) = answer(request).await;
                respond(&mut sock, status, &body).await;
            });
        }
    });
    (url, task)
}
