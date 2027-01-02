//! Always-on bounded harness stderr. Only scrubbed snapshots enter the per-attempt outbox.
use std::collections::VecDeque;
use std::os::fd::AsRawFd;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::json;
use tokio::io::AsyncReadExt;
use tokio::process::{Child, ChildStderr};
use tokio::sync::{mpsc, oneshot};
use tokio::time::Instant;

use crate::hosts::Events;
use crate::redact::{self, Merged, Redactor};

const BYTES: usize = 64 * 1024;
const LINES: usize = 200;
const LINE_BYTES: usize = 8192;
/// The longest the end of a turn waits for what its process has already written (`Stderr::settle`).
const SETTLE: Duration = Duration::from_millis(100);

pub(crate) fn safe(text: &str, scrub: &Redactor) -> String {
    static SHAPES: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
    let shapes = SHAPES.get_or_init(|| regex::Regex::new(r"(?i)(?:bearer|basic)\s+\S+|\b(?:sk|pk|xai|gsk|ghp|github_pat)[-_][\w-]{6,}|\b[A-Za-z0-9_+=-]{32,}\b|(?:password|token|api[_ -]?key|secret)\s*[:=]\s*\S+").unwrap());
    shapes
        .replace_all(
            &redact::scrub_credentials_with(text, &[scrub]),
            "[redacted]",
        )
        .into_owned()
}

/// A failed tool call's output kept for the run's capture: its last lines, at most this many bytes.
const FAILED_LINES: usize = 40;
const FAILED_BYTES: usize = 4096;
/// The command or input of a failed call, clipped.
const FAILED_COMMAND_CHARS: usize = 1000;
/// Failed calls a run keeps; the newest win.
pub const FAILED_KEPT: usize = 20;

/// The end of `text`: its last FAILED_LINES lines, cut to FAILED_BYTES at a line start where it can be.
fn failed_tail(text: &str) -> String {
    let lines: Vec<&str> = text.trim_end().lines().collect();
    let mut tail = lines[lines.len().saturating_sub(FAILED_LINES)..].join("\n");
    if tail.len() > FAILED_BYTES {
        let mut at = tail.len() - FAILED_BYTES;
        while !tail.is_char_boundary(at) {
            at += 1;
        }
        // A line cut part way is left out: half a token no longer looks like one to the scrubber.
        at = tail[at..].find('\n').map_or(at, |n| at + n + 1);
        tail = tail[at..].to_string();
    }
    tail
}

/// The start of a command or a tool's JSON input, at most `chars` of it. The word or quoted value the cut falls in is
/// left out whole: half a secret no longer looks like one, nor matches the turn's redactor, which reads it later.
pub(crate) fn clip_command(text: &str, chars: usize) -> &str {
    let Some((at, _)) = text.char_indices().nth(chars) else {
        return text;
    };
    let end = text[..at].rfind(|c: char| c.is_whitespace() || c == '"' || c == '\'');
    &text[..end.unwrap_or(0)]
}

/// A failed tool call (a non-zero exit, an error or a timeout) as the runner keeps it for the run's capture: which
/// call, what it ran (its command, or its input when it has none) and the end of what it printed, all scrubbed.
/// It is a `diagnostic` the runner moves to its own capped row (Runner::attempt_events), never a `tool` event:
/// tool output does not go into events or lists. A successful call keeps nothing here.
pub fn failed_tool(
    item_id: &str,
    tool: &str,
    command: &str,
    output: &str,
    exit_code: Option<i64>,
) -> serde_json::Value {
    let none = Redactor::new(&[]);
    json!({"kind": "diagnostic", "failed_tool": {
        "item_id": item_id,
        "tool": tool,
        // Scrubbed whole before it is cut, the output too: a token cut in half no longer looks like one.
        "command": clip_command(&safe(command.trim(), &none), FAILED_COMMAND_CHARS),
        "exit_code": exit_code,
        "output_tail": failed_tail(&safe(output, &none)),
    }})
}

/// A failed call's detail with the turn's own secrets taken out too, as the runner stores it.
pub fn scrub_failed_tool(
    detail: &serde_json::Value,
    redactor: Option<&Redactor>,
) -> serde_json::Value {
    let none = Redactor::new(&[]);
    let scrub = redactor.unwrap_or(&none);
    let mut kept = detail.clone();
    for key in ["command", "output_tail", "tool", "item_id"] {
        if let Some(text) = detail[key].as_str() {
            kept[key] = json!(safe(text, scrub));
        }
    }
    kept
}

/// Asks the reader for what the process has written so far (`Stderr::settle`): read until the pipe is empty or `by`,
/// sent on, then answered.
struct Settle {
    by: Instant,
    done: oneshot::Sender<()>,
}

/// Whether bytes wait in the pipe now, asked of the kernel: the runtime may not have heard of them yet.
fn waiting(pipe: &ChildStderr) -> bool {
    let mut fd = libc::pollfd {
        fd: pipe.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    // SAFETY: one valid pollfd, on a descriptor `pipe` keeps open, and no wait.
    unsafe { libc::poll(&mut fd, 1, 0) > 0 && fd.revents & libc::POLLIN != 0 }
}

#[derive(Clone, Default)]
pub struct Stderr(
    Arc<Mutex<VecDeque<String>>>,
    Arc<std::sync::atomic::AtomicBool>,
    Arc<tokio::sync::Notify>,
    Arc<tokio::sync::Notify>,
    /// The redactors of the attempts the process has run for (`lend`).
    Arc<Mutex<Vec<Arc<Redactor>>>>,
    /// Whether the lines hold something not sent yet; read and changed only with the lines locked.
    Arc<AtomicBool>,
    /// The way to the reader, once there is one (`settle`).
    Arc<Mutex<Option<mpsc::UnboundedSender<Settle>>>>,
);

impl Stderr {
    pub fn capture(child: &mut Child, tx: Events, env: &crate::env::Env) -> Self {
        Self::capture_with(
            child,
            move |value| {
                let _ = tx.send(value);
            },
            env,
        )
    }

    pub fn capture_with(
        child: &mut Child,
        send: impl Fn(serde_json::Value) + Send + 'static,
        env: &crate::env::Env,
    ) -> Self {
        let scrub = Arc::new(Redactor::new(&redact::env_secrets(env)));
        Self::capture_scrubbed(child, send, scrub)
    }

    /// `capture_with`, masking what `scrub` holds when each line comes: a process that serves several turns has each
    /// one's secrets added to it.
    pub fn capture_scrubbed(
        child: &mut Child,
        send: impl Fn(serde_json::Value) + Send + 'static,
        scrub: Arc<Redactor>,
    ) -> Self {
        let tail = Self::default();
        let Some(mut pipe) = child.stderr.take() else {
            tail.1.store(true, std::sync::atomic::Ordering::SeqCst);
            return tail;
        };
        let (asks, mut asked) = mpsc::unbounded_channel::<Settle>();
        *tail.6.lock().unwrap() = Some(asks);
        let kept = tail.clone();
        tokio::spawn(async move {
            let mut buf = [0u8; 4096];
            let mut pending = Vec::new();
            let mut oversized = false;
            let mut every = Merged::default();
            let mut tick = tokio::time::interval(Duration::from_secs(1));
            let mut settling: Option<Settle> = None;
            loop {
                if let Some(ask) =
                    settling.take_if(|ask| !waiting(&pipe) || Instant::now() >= ask.by)
                {
                    // A line still without its end stays in `pending`: half a secret would not be masked.
                    kept.say(&send);
                    let _ = ask.done.send(());
                }
                tokio::select! {
                    read = async { tokio::select! {
                        read = pipe.read(&mut buf) => read,
                        _ = kept.3.notified() => Ok(0),
                    }} => {
                        let n = read.unwrap_or(0);
                        if n == 0 {
                            if !pending.is_empty() || oversized {
                                kept.push(if oversized { "[oversized stderr line omitted]".into() } else {
                                    kept.scrubbed(&pending, &scrub, &mut every)
                                });
                            }
                            kept.say(&send);
                            kept.1.store(true, std::sync::atomic::Ordering::SeqCst);
                            kept.2.notify_one();
                            break;
                        }
                        for b in &buf[..n] {
                            if *b == b'\n' {
                                let line = if oversized { "[oversized stderr line omitted]".into() } else {
                                    kept.scrubbed(&pending, &scrub, &mut every)
                                };
                                kept.push(line);
                                pending.clear();
                                oversized = false;
                            } else if pending.len() < LINE_BYTES && !oversized { pending.push(*b); }
                            else { pending.clear(); oversized = true; }
                        }
                    }
                    _ = tick.tick() => kept.say(&send),
                    Some(ask) = asked.recv(), if settling.is_none() => settling = Some(ask),
                }
            }
        });
        tail
    }

    /// `line` with the process's own secrets (`scrub`, its environment's) and every lent attempt's taken out, all
    /// matched at once (`every`): one secret that begins another never leaves the other's rest behind.
    fn scrubbed(&self, line: &[u8], scrub: &Redactor, every: &mut Merged) -> String {
        let lent = self.4.lock().unwrap().clone();
        let mut all = vec![scrub];
        all.extend(lent.iter().map(|r| r.as_ref()));
        let every = every.of(&all);
        safe(&String::from_utf8_lossy(&every.scrub_bytes(line)), every)
    }

    /// The process runs for an attempt whose secrets `redactor` holds, those added later too: what it says from now on
    /// is scrubbed of them as long as it lives. A process kept between turns gathers every turn's, so its stderr is
    /// safe in whichever turn's tail it lands.
    pub fn lend(&self, redactor: Option<Arc<Redactor>>) {
        let Some(redactor) = redactor else {
            return;
        };
        let mut lent = self.4.lock().unwrap();
        if !lent.iter().any(|r| Arc::ptr_eq(r, &redactor)) {
            lent.push(redactor);
        }
    }

    fn push(&self, line: String) {
        let mut lines = self.0.lock().unwrap();
        lines.push_back(line);
        while lines.len() > LINES || lines.iter().map(|l| l.len() + 1).sum::<usize>() > BYTES {
            lines.pop_front();
        }
        self.5.store(true, Ordering::SeqCst);
    }

    /// Sends the tail when it holds something not sent yet. The lines stay locked meanwhile, so a `clear` comes
    /// wholly before or after it.
    fn say(&self, send: &impl Fn(serde_json::Value)) {
        let lines = self.0.lock().unwrap();
        if self.5.swap(false, Ordering::SeqCst) {
            send(json!({"kind": "diagnostic", "stderr_tail": joined(&lines)}));
        }
    }

    /// What the process, which goes on running, has written until now is read and sent to whoever hears it: before a
    /// turn's end lets go of a process that is kept, and before the next turn starts its own page (`clear`). At most
    /// SETTLE, and no wait at all with nothing to read.
    pub async fn settle(&self) {
        let asks = self.6.lock().unwrap().clone();
        let Some(asks) = asks else {
            return;
        };
        let by = Instant::now() + SETTLE;
        let (done, heard) = oneshot::channel();
        if asks.send(Settle { by, done }).is_ok() {
            let _ = tokio::time::timeout_at(by, heard).await;
        }
    }

    /// A reaped process may have unread stderr in its pipe. Background children can keep it open, so bound the drain.
    pub async fn drained(&self) {
        let done = self.2.notified();
        if !self.1.load(std::sync::atomic::Ordering::SeqCst) {
            if tokio::time::timeout(Duration::from_millis(100), done)
                .await
                .is_err()
            {
                self.3.notify_one();
                let _ = tokio::time::timeout(Duration::from_millis(100), self.2.notified()).await;
            }
        }
    }

    /// Forget what a process kept between turns said in an earlier turn, so a failure carries only its own turn's.
    /// The redactors lent stay: the process can still print an earlier turn's secret.
    pub fn clear(&self) {
        let mut lines = self.0.lock().unwrap();
        lines.clear();
        self.5.store(false, Ordering::SeqCst);
    }

    pub fn tail(&self) -> String {
        joined(&self.0.lock().unwrap())
    }
}

fn joined(lines: &VecDeque<String>) -> String {
    lines.iter().cloned().collect::<Vec<_>>().join("\n")
}

pub fn process_reason(code: i32, stderr: &str) -> String {
    let _ = stderr; // Stderr may quote a child tool; it cannot establish a kernel OOM kill.
    if code < 0 {
        format!("Process exited (signal {})", -code)
    } else {
        format!("Process exited (exit code {code})")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn tail_is_bounded_and_a_kill_is_not_guessed_to_be_oom() {
        let t = Stderr::default();
        for n in 0..300 {
            t.push(format!("line {n}"));
        }
        assert_eq!(t.tail().lines().count(), 200);
        assert!(t.tail().starts_with("line 100\n"));
        for _ in 0..100 {
            t.push("x".repeat(8000));
        }
        assert!(t.tail().len() <= BYTES);
        assert_eq!(
            safe(
                "/workspace/project/runner/src/hosts/claude.rs",
                &Redactor::new(&[])
            ),
            "/workspace/project/runner/src/hosts/claude.rs"
        );
        assert_eq!(process_reason(-15, ""), "Process exited (signal 15)");
        assert_eq!(process_reason(-9, ""), "Process exited (signal 9)");
        assert_eq!(
            process_reason(-9, "out of memory"),
            "Process exited (signal 9)"
        );
    }

    #[test]
    fn a_secret_across_the_end_of_a_long_command_leaves_no_part_of_it() {
        let granted = "granted.value.of.acme";
        // The token has a known shape. The granted value has none: only the turn's redactor knows it.
        for secret in ["ghp_0123456789abcdefghij", granted] {
            let start = format!("deploy {} ", "a.b ".repeat(FAILED_COMMAND_CHARS / 4 - 4));
            assert!(start.len() < FAILED_COMMAND_CHARS);
            assert!(start.len() + secret.len() > FAILED_COMMAND_CHARS);
            let kept = failed_tool("c1", "shell", &format!("{start}{secret} now"), "", Some(1));
            let kept = scrub_failed_tool(
                &kept["failed_tool"],
                Some(&Redactor::new(&[granted.to_string()])),
            );
            let command = kept["command"].as_str().unwrap();
            assert!(command.starts_with("deploy a.b"), "{command}");
            assert!(!command.contains(&secret[..4]), "{command}");
        }
        // A running turn's value with spaces in it could be cut between its words.
        let secret = "correct horse battery\nstaple of acme";
        redact::register(
            "a-long-failed-command",
            Arc::new(Redactor::new(&[secret.to_string()])),
        );
        let start = "deploy ".repeat(FAILED_COMMAND_CHARS / 7 - 2);
        let kept = failed_tool("c1", "shell", &format!("{start}{secret} now"), "", Some(1));
        redact::release("a-long-failed-command");
        let command = kept["failed_tool"]["command"].as_str().unwrap();
        assert!(command.starts_with("deploy deploy"), "{command}");
        assert!(!command.contains("correct"), "{command}");
        assert_eq!(clip_command("cargo build", 11), "cargo build");
        assert_eq!(
            clip_command(r#"{"path":"a.md","key":"granted.value"}"#, 28),
            r#"{"path":"a.md","key":"#
        );
        assert_eq!(clip_command("granted.value.of.acme", 7), "");
    }

    #[tokio::test]
    async fn drain_closes_a_pipe_inherited_by_a_live_child() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let mut child = tokio::process::Command::new("sh")
            .args(["-c", "exec 3<&0; cat <&3 >&2 & echo $!; echo before >&2"])
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .unwrap();
        // Keep cat's stdin open so it retains stderr after its parent exits.
        let input = child.stdin.take();
        child.wait().await.unwrap();
        let tail = Stderr::capture(&mut child, tx, &crate::env::Env::new());
        let started = std::time::Instant::now();
        tail.drained().await;
        assert!(started.elapsed() >= Duration::from_millis(90));
        assert_eq!(tail.tail(), "before");
        while tokio::time::timeout(Duration::from_secs(1), rx.recv())
            .await
            .unwrap()
            .is_some()
        {}
        drop(input);
    }

    /// A granted value with non-ASCII in it, written to stderr as UTF-16: scrubbed as bytes before the line is
    /// decoded, so the emitted diagnostic holds the mark and none of the value (Review on c4b9a23).
    #[tokio::test]
    async fn a_non_ascii_secret_in_utf16_on_stderr_is_masked_in_the_emitted_event() {
        // The process's own (its environment's) and one only an attempt lent it (Stderr::lend).
        for lent in [false, true] {
            use tokio::io::AsyncWriteExt;
            let secret = "granted-wïde-sécret";
            let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
            let mut env = crate::env::Env::new();
            if !lent {
                env.insert("TICO_TEST_TOKEN".into(), secret.into());
            }
            let escaped: String = secret
                .encode_utf16()
                .flat_map(|u| u.to_le_bytes())
                .map(|b| format!("\\{b:03o}"))
                .collect();
            let mut child = tokio::process::Command::new("sh")
                .args(["-c", &format!("read l; printf 'failure {escaped}\\n' >&2")])
                .stdin(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .spawn()
                .unwrap();
            let tail = Stderr::capture(&mut child, tx, &env);
            if lent {
                tail.lend(Some(Arc::new(Redactor::new(&[secret.to_string()]))));
            }
            let mut stdin = child.stdin.take().unwrap();
            stdin.write_all(b"go\n").await.unwrap();
            drop(stdin);
            child.wait().await.unwrap();
            let ev = tokio::time::timeout(Duration::from_secs(5), rx.recv())
                .await
                .unwrap()
                .unwrap();
            let shown = ev["stderr_tail"].as_str().unwrap();
            let ascii: String = "granted-w".chars().flat_map(|c| [c, '\0']).collect();
            assert!(shown.starts_with("failure "), "{lent} {shown:?}");
            assert!(shown.contains(crate::redact::MASK), "{lent} {shown:?}");
            assert!(
                !shown.contains(&ascii) && !tail.tail().contains(&ascii),
                "{lent} {shown:?}"
            );
        }
    }

    #[test]
    fn stderr_lines_share_one_masker_until_there_is_more_to_hide() {
        let own = Redactor::new(&["synthetic-own-value".to_string()]);
        let first = Arc::new(Redactor::new(&["synthetic-first-turn".to_string()]));
        let tail = Stderr::default();
        tail.lend(Some(first.clone()));
        let mut every = Merged::default();
        let mut say = |line: &str| tail.scrubbed(line.as_bytes(), &own, &mut every);
        let before = redact::builds();
        for _ in 0..50 {
            assert_eq!(say("synthetic-own-value synthetic-first-turn"), "•••• ••••");
        }
        // One, and any a turn of another test needs: masking looks at every turn running.
        assert!(redact::builds() - before < 10);
        // A value, a code and a redactor that come later are hidden from the next line on.
        first.add(&["synthetic-later-value".to_string()]);
        assert_eq!(say("synthetic-later-value"), "••••");
        first.add_codes(&["135791".to_string()]);
        assert_eq!(say("code 135791"), "code ••••");
        tail.lend(Some(Arc::new(Redactor::new(&[
            "synthetic-second-turn".to_string()
        ]))));
        assert_eq!(say("synthetic-second-turn"), "••••");
    }

    #[tokio::test]
    async fn stderr_is_drained_and_scrubbed_without_a_provider_stream() {
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let mut child = tokio::process::Command::new("sh")
            .args([
                "-c",
                "printf 'failure sk-test_abcdefghijklmnop0123456789\\n' >&2; kill -TERM $$",
            ])
            .stderr(std::process::Stdio::piped())
            .spawn()
            .unwrap();
        let tail = Stderr::capture(&mut child, tx, &crate::env::Env::new());
        let code = crate::hosts::return_code(&child.wait().await);
        let ev = tokio::time::timeout(Duration::from_secs(5), rx.recv())
            .await
            .unwrap()
            .unwrap();
        assert!(ev["stderr_tail"].as_str().unwrap().contains("failure"));
        assert!(!tail.tail().contains("abcdefghijklmnop"));
        assert_eq!(code, -15);
    }

    /// A process kept between turns says one turn's secrets while running for the next: every attempt's redactor lent
    /// to it, a secret added to one after it was lent too, scrubs its stderr for as long as it lives.
    #[tokio::test]
    async fn a_kept_processs_stderr_is_scrubbed_of_every_attempts_secrets_it_was_lent() {
        use tokio::io::AsyncWriteExt;
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let mut child = tokio::process::Command::new("sh")
            .args(["-c", "while read l; do echo \"said $l\" >&2; done"])
            .stdin(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .unwrap();
        let tail = Stderr::capture(&mut child, tx, &crate::env::Env::new());
        let first = Arc::new(Redactor::new(&["synthetic-first-turn".to_string()]));
        let second = Arc::new(Redactor::new(&["synthetic-second-turn".to_string()]));
        // One that the first's secret begins: its rest is masked too, whichever was lent first.
        let longer = Arc::new(Redactor::new(&[
            "synthetic-first-turn-and-its-tail".to_string()
        ]));
        tail.lend(Some(first.clone()));
        tail.lend(Some(second));
        tail.lend(Some(longer));
        first.add(&["synthetic-added-later".to_string()]);
        let mut stdin = child.stdin.take().unwrap();
        stdin
            .write_all(b"synthetic-first-turn\nsynthetic-second-turn\nsynthetic-added-later\nsynthetic-first-turn-and-its-tail\n")
            .await
            .unwrap();
        drop(stdin);
        child.wait().await.unwrap();
        tail.drained().await;
        let mut shown = tail.tail();
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(2), rx.recv()).await {
            shown.push_str(ev["stderr_tail"].as_str().unwrap_or_default());
        }
        assert_eq!(tail.tail().lines().count(), 4, "{shown:?}");
        assert!(
            !shown.contains("synthetic-") && !shown.contains("its-tail"),
            "{shown:?}"
        );
    }

    /// A process that prints on its stderr what each line of its stdin says, `\n` in it as a line's end, and answers
    /// `ok` on its stdout once it has.
    struct Echo {
        child: Child,
        stdin: tokio::process::ChildStdin,
        answers: tokio::io::Lines<tokio::io::BufReader<tokio::process::ChildStdout>>,
    }

    impl Echo {
        fn start() -> Echo {
            use tokio::io::AsyncBufReadExt;
            let mut child = tokio::process::Command::new("sh")
                .args(["-c", "while read -r l; do printf \"$l\" >&2; echo ok; done"])
                .stdin(std::process::Stdio::piped())
                .stdout(std::process::Stdio::piped())
                .stderr(std::process::Stdio::piped())
                .kill_on_drop(true)
                .spawn()
                .unwrap();
            let stdin = child.stdin.take().unwrap();
            let answers = tokio::io::BufReader::new(child.stdout.take().unwrap()).lines();
            Echo {
                child,
                stdin,
                answers,
            }
        }

        async fn print(&mut self, text: &str) {
            use tokio::io::AsyncWriteExt;
            self.stdin
                .write_all(format!("{text}\n").as_bytes())
                .await
                .unwrap();
            assert_eq!(
                self.answers.next_line().await.unwrap().as_deref(),
                Some("ok")
            );
        }
    }

    fn sent(rx: &mut mpsc::UnboundedReceiver<serde_json::Value>) -> Vec<String> {
        std::iter::from_fn(|| rx.try_recv().ok())
            .map(|ev| ev["stderr_tail"].as_str().unwrap().to_string())
            .collect()
    }

    /// Turns shorter than the reader's second: each one's lines are sent by the time it has settled, with none of the
    /// turn before it, and the process is still read afterwards.
    #[tokio::test]
    async fn a_live_process_settles_each_turns_stderr_before_the_next_starts_its_own() {
        let mut echo = Echo::start();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let tail = Stderr::capture(&mut echo.child, tx, &crate::env::Env::new());
        for turn in ["first", "second", "third"] {
            echo.print(&format!("{turn} complaint\\n")).await;
            tail.settle().await;
            assert_eq!(
                sent(&mut rx).last().map(String::as_str),
                Some(format!("{turn} complaint").as_str())
            );
            // Nothing new: nothing more is said.
            tail.settle().await;
            assert!(sent(&mut rx).is_empty());
            tail.clear();
        }
        // An emptied page is not sent as one.
        tail.settle().await;
        assert!(sent(&mut rx).is_empty());
    }

    /// A secret whose line is not finished when a turn settles is never sent in part, and is masked whole once it is,
    /// though the page it began on was cleared: the redactors lent stay with the process.
    #[tokio::test]
    async fn a_line_cut_by_a_settle_waits_for_its_end_and_stays_masked() {
        let mut echo = Echo::start();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let tail = Stderr::capture(&mut echo.child, tx, &crate::env::Env::new());
        tail.lend(Some(Arc::new(Redactor::new(&[
            "synthetic-first-turn".to_string()
        ]))));
        echo.print("whole\\nsays synthetic-fi").await;
        tail.settle().await;
        let before = sent(&mut rx);
        assert!(!before.is_empty() && before.iter().all(|line| line == "whole"));
        assert_eq!(tail.tail(), "whole");
        tail.clear();
        tail.lend(Some(Arc::new(Redactor::new(&[
            "synthetic-second-turn".to_string()
        ]))));
        echo.print("rst-turn\\nagain synthetic-first-turn synthetic-second-turn\\n")
            .await;
        tail.settle().await;
        let after = sent(&mut rx);
        assert!(after
            .iter()
            .all(|line| !line.contains("synthetic") && !line.contains("rst-turn")));
        assert_eq!(
            after.last().map(String::as_str),
            Some("says ••••\nagain •••• ••••")
        );
    }

    /// A settle ends in its time while the process never stops writing, and at once when it has gone or never was.
    #[tokio::test]
    async fn a_settle_is_short_whatever_the_process_does() {
        let mut child = tokio::process::Command::new("sh")
            .args(["-c", "while :; do echo noise >&2; done"])
            .stderr(std::process::Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let (tx, _rx) = mpsc::unbounded_channel();
        let tail = Stderr::capture(&mut child, tx, &crate::env::Env::new());
        // Require a live writer before measuring the bound. Leave room for scheduling on CI.
        tokio::time::timeout(Duration::from_secs(5), async {
            while tail.tail().is_empty() {
                tokio::time::sleep(Duration::from_millis(1)).await;
            }
        })
        .await
        .unwrap();
        let within = SETTLE + Duration::from_millis(200);
        tokio::time::timeout(within, tail.settle()).await.unwrap();
        child.kill().await.unwrap();
        tail.drained().await;
        tokio::time::timeout(within, tail.settle()).await.unwrap();
        tokio::time::timeout(within, Stderr::default().settle())
            .await
            .unwrap();
    }
}
