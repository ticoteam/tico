//! The runner's DevTools connection to one Chrome. Chrome speaks CDP over `--remote-debugging-pipe` (fd 3 in, fd 4
//! out, NUL-separated JSON), so it has no debugging port any process could reach, and only the runner holds the
//! pipe. Calls are numbered here and each reply finds its waiter by its id; events are dropped (no domain is
//! enabled, `Runtime` least of all: a page can tell when it is).

use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::{mpsc, oneshot, watch};

pub(super) const CALL_TIMEOUT: Duration = Duration::from_secs(120);
/// A single CDP message larger than this (a full-page screenshot is a few MB) ends the connection.
const MESSAGE_LIMIT: usize = 256 * 1024 * 1024;
/// The read buffer is shrunk back once a message past this has gone through it.
const KEPT_CAPACITY: usize = 1024 * 1024;

/// The calls waiting for Chrome's reply, by wire id.
#[derive(Default)]
pub struct Mux {
    pending: HashMap<u64, oneshot::Sender<Value>>,
    closed: bool,
}

impl Mux {
    /// The text of call `wire_id` for Chrome; its reply goes to `tx`.
    pub fn call(
        &mut self,
        wire_id: u64,
        method: &str,
        params: Value,
        session: Option<&str>,
        tx: oneshot::Sender<Value>,
    ) -> String {
        self.pending.insert(wire_id, tx);
        let mut msg = json!({"id": wire_id, "method": method, "params": params});
        if let Some(s) = session {
            msg["sessionId"] = json!(s);
        }
        msg.to_string()
    }

    /// Where a message from Chrome goes: the waiter of its id, or nowhere (an event, or a call that gave up).
    pub fn chrome_message(&mut self, msg: &Value) -> Option<oneshot::Sender<Value>> {
        let wire = msg.get("id").and_then(|i| i.as_u64())?;
        self.pending.remove(&wire)
    }

    fn forget(&mut self, wire_id: u64) {
        self.pending.remove(&wire_id);
    }

    fn close(&mut self) {
        self.closed = true;
        self.pending.clear();
    }
}

pub struct Browser {
    out: mpsc::UnboundedSender<String>,
    mux: Mutex<Mux>,
    next: AtomicU64,
    gone: watch::Receiver<bool>,
}

impl Browser {
    /// Talk to Chrome over its pipe ends: `to_chrome` (its fd 3) and `from_chrome` (its fd 4).
    pub fn start(
        mut to_chrome: tokio::net::unix::pipe::Sender,
        mut from_chrome: tokio::net::unix::pipe::Receiver,
    ) -> Arc<Browser> {
        let (out, mut queue) = mpsc::unbounded_channel::<String>();
        let (gone_tx, gone) = watch::channel(false);
        let browser = Arc::new(Browser {
            out,
            mux: Mutex::new(Mux::default()),
            next: AtomicU64::new(1),
            gone,
        });
        tokio::spawn(async move {
            while let Some(text) = queue.recv().await {
                let mut bytes = text.into_bytes();
                bytes.push(0);
                if to_chrome.write_all(&bytes).await.is_err() {
                    break;
                }
            }
        });
        let weak = Arc::downgrade(&browser);
        tokio::spawn(async move {
            let mut buf: Vec<u8> = Vec::with_capacity(1 << 16);
            let mut chunk = vec![0u8; 1 << 16];
            'read: loop {
                let n = match from_chrome.read(&mut chunk).await {
                    Ok(0) | Err(_) => break,
                    Ok(n) => n,
                };
                // Only the bytes just read can hold a NUL not seen yet: a message in many reads is scanned once.
                let mut from = buf.len();
                buf.extend_from_slice(&chunk[..n]);
                let mut start = 0;
                while let Some(i) = buf[from..].iter().position(|b| *b == 0) {
                    let end = from + i;
                    let Some(b) = weak.upgrade() else {
                        break 'read;
                    };
                    b.incoming(&buf[start..end]);
                    (start, from) = (end + 1, end + 1);
                }
                if start > 0 {
                    buf.drain(..start);
                    // A large message (a screenshot) leaves no buffer its size behind for the session's life.
                    if buf.capacity() > KEPT_CAPACITY {
                        buf.shrink_to(1 << 16);
                    }
                }
                if buf.len() > MESSAGE_LIMIT {
                    break;
                }
            }
            let _ = gone_tx.send(true);
            if let Some(b) = weak.upgrade() {
                // Every waiting call fails at once, and no call registering after this can slip in.
                b.mux.lock().unwrap().close();
            }
        });
        browser
    }

    fn incoming(&self, raw: &[u8]) {
        let Ok(msg) = serde_json::from_slice::<Value>(raw) else {
            return;
        };
        let waiter = self.mux.lock().unwrap().chrome_message(&msg);
        if let Some(tx) = waiter {
            let _ = tx.send(msg);
        }
    }

    pub fn alive(&self) -> bool {
        !*self.gone.borrow()
    }

    /// A CDP call; Err carries Chrome's error message (never a parameter).
    pub async fn call(
        &self,
        method: &str,
        params: Value,
        session: Option<&str>,
    ) -> Result<Value, String> {
        self.call_within(method, params, session, CALL_TIMEOUT)
            .await
    }

    pub async fn call_within(
        &self,
        method: &str,
        params: Value,
        session: Option<&str>,
        wait: Duration,
    ) -> Result<Value, String> {
        struct PendingGuard<'a> {
            mux: &'a Mutex<Mux>,
            id: u64,
            armed: bool,
        }
        impl Drop for PendingGuard<'_> {
            fn drop(&mut self) {
                if self.armed {
                    self.mux.lock().unwrap().forget(self.id);
                }
            }
        }

        let (tx, rx) = oneshot::channel();
        let id = self.next.fetch_add(1, Ordering::SeqCst);
        let text = {
            let mut mux = self.mux.lock().unwrap();
            if mux.closed || !self.alive() {
                return Err("the browser is not running".into());
            }
            mux.call(id, method, params, session, tx)
        };
        let mut guard = PendingGuard {
            mux: &self.mux,
            id,
            armed: true,
        };
        if self.out.send(text).is_err() {
            return Err("the browser is not running".into());
        }
        let reply = match tokio::time::timeout(wait, rx).await {
            Ok(Ok(r)) => {
                guard.armed = false;
                r
            }
            Ok(Err(_)) => {
                guard.armed = false;
                return Err("the browser stopped".into());
            }
            Err(_) => {
                return Err(format!("{method} did not answer"));
            }
        };
        if let Some(e) = reply.get("error") {
            return Err(e["message"]
                .as_str()
                .unwrap_or("CDP error")
                .chars()
                .take(200)
                .collect());
        }
        Ok(reply["result"].clone())
    }

    /// Attach to a target (flattened): the session id its calls carry.
    pub async fn attach(&self, target: &str) -> Result<String, String> {
        let r = self
            .call(
                "Target.attachToTarget",
                json!({"targetId": target, "flatten": true}),
                None,
            )
            .await?;
        Ok(r["sessionId"].as_str().ok_or("no session")?.to_string())
    }

    pub async fn detach(&self, session: &str) {
        let _ = self
            .call_within(
                "Target.detachFromTarget",
                json!({"sessionId": session}),
                None,
                Duration::from_secs(5),
            )
            .await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reply_finds_its_waiter_and_an_event_or_unknown_id_goes_nowhere() {
        let mut mux = Mux::default();
        let (tx, mut rx) = oneshot::channel();
        let text = mux.call(
            7,
            "Page.navigate",
            json!({"url": "https://acme.example/"}),
            Some("S1"),
            tx,
        );
        let sent: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(
            (sent["id"].as_u64(), sent["sessionId"].as_str()),
            (Some(7), Some("S1"))
        );
        assert!(mux
            .chrome_message(&json!({"method": "Page.loadEventFired", "sessionId": "S1"}))
            .is_none());
        assert!(mux
            .chrome_message(&json!({"id": 99, "result": {}}))
            .is_none());
        let reply = json!({"id": 7, "result": {"frameId": "F"}});
        mux.chrome_message(&reply)
            .unwrap()
            .send(reply.clone())
            .unwrap();
        assert_eq!(rx.try_recv().unwrap(), reply);
        assert!(mux.pending.is_empty());
    }

    #[tokio::test]
    async fn a_reply_in_many_reads_and_the_one_after_it_in_the_same_read_both_arrive() {
        let (to_chrome, _chrome_reads) = tokio::net::unix::pipe::pipe().unwrap();
        let (mut chrome_writes, from_chrome) = tokio::net::unix::pipe::pipe().unwrap();
        let browser = Browser::start(to_chrome, from_chrome);
        let big = "x".repeat(3 << 20);
        let mut wire = format!(r#"{{"id":1,"result":{{"data":"{big}"}}}}"#).into_bytes();
        wire.push(0);
        wire.extend_from_slice(br#"{"id":2,"result":{"ok":true}}"#);
        wire.push(0);
        let writer = tokio::spawn(async move {
            for piece in wire.chunks(40_000) {
                chrome_writes.write_all(piece).await.unwrap();
            }
            chrome_writes
        });
        let wait = Duration::from_secs(10);
        let (first, second) = tokio::join!(
            browser.call_within("Page.captureScreenshot", json!({}), None, wait),
            browser.call_within("Browser.getVersion", json!({}), None, wait),
        );
        assert_eq!(first.unwrap()["data"].as_str().unwrap().len(), 3 << 20);
        assert_eq!(second.unwrap(), json!({"ok": true}));
        let _chrome = writer.await.unwrap();
    }

    #[tokio::test]
    async fn call_after_reader_exit_fails_immediately() {
        let (to_chrome, _chrome_reads) = tokio::net::unix::pipe::pipe().unwrap();
        let (chrome_writes, from_chrome) = tokio::net::unix::pipe::pipe().unwrap();
        let browser = Browser::start(to_chrome, from_chrome);

        // Close Chrome's write end so the reader exits and marks Mux closed.
        drop(chrome_writes);
        let mut gone = browser.gone.clone();
        tokio::time::timeout(Duration::from_secs(2), gone.wait_for(|g| *g))
            .await
            .expect("reader must report Chrome's exit")
            .expect("reader must send the exit signal before dropping it");

        let err = tokio::time::timeout(
            Duration::from_secs(1),
            browser.call_within(
                "Browser.getVersion",
                json!({}),
                None,
                Duration::from_secs(30),
            ),
        )
        .await
        .expect("call after reader exit must not hang for 30s")
        .unwrap_err();
        assert_eq!(err, "the browser is not running");
        assert!(browser.mux.lock().unwrap().pending.is_empty());
        assert!(browser.mux.lock().unwrap().closed);
    }

    #[tokio::test]
    async fn send_error_forgets_pending_while_reader_is_open() {
        // The writer can exit while the reader still reports a live connection.
        let (out, queue) = mpsc::unbounded_channel();
        drop(queue);
        let (_gone_tx, gone) = watch::channel(false);
        let browser = Browser {
            out,
            mux: Mutex::new(Mux::default()),
            next: AtomicU64::new(1),
            gone,
        };

        let err = browser
            .call("Browser.getVersion", json!({}), None)
            .await
            .unwrap_err();
        assert_eq!(err, "the browser is not running");
        assert!(
            browser.mux.lock().unwrap().pending.is_empty(),
            "send error must forget pending mux entry"
        );
    }
}
