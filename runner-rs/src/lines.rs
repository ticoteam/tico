//! A child's output read a line at a time, with a cap on one line. `tokio::io::Lines` and `read_until` buffer until the
//! newline however long that takes, so a harness or helper that writes one record with no newline would grow the
//! runner's heap (shared by every turn on this computer) without end. Here a line past LIMIT fails the read
//! (`InvalidData`), which its reader treats as it does a broken pipe: that one job's output ends, nothing else.

use tokio::io::{AsyncBufReadExt, AsyncRead, BufReader};

/// The longest line read: well past any one stream-json or JSON-RPC record (a tool result or a screenshot is a few MB).
pub const LIMIT: usize = 64 * 1024 * 1024;

pub struct Lines<R> {
    reader: BufReader<R>,
    line: Vec<u8>,
    limit: usize,
    /// A line ran past the limit: the stream is out of step, so every later read fails too.
    failed: bool,
}

/// `inner`'s output, a line at a time, at most LIMIT bytes a line.
pub fn lines<R: AsyncRead>(inner: R) -> Lines<R> {
    Lines {
        reader: BufReader::new(inner),
        line: Vec::new(),
        limit: LIMIT,
        failed: false,
    }
}

fn too_long() -> std::io::Error {
    std::io::Error::new(
        std::io::ErrorKind::InvalidData,
        "a line past the runner's limit",
    )
}

impl<R: AsyncRead + Unpin> Lines<R> {
    /// The next record ending at LF, without it (as read: a CR before it stays). Ok(None) at the end. Cancel-safe: what
    /// was read of a record is kept for the next call.
    pub async fn next_bytes(&mut self) -> std::io::Result<Option<Vec<u8>>> {
        if self.failed {
            return Err(too_long());
        }
        loop {
            let buf = self.reader.fill_buf().await?;
            if buf.is_empty() {
                if self.line.is_empty() {
                    return Ok(None);
                }
                return Ok(Some(std::mem::take(&mut self.line)));
            }
            let (take, done) = match buf.iter().position(|&b| b == b'\n') {
                Some(i) => (i + 1, true),
                None => (buf.len(), false),
            };
            if self.line.len() + take > self.limit + 1 {
                self.line = Vec::new();
                self.failed = true;
                return Err(too_long());
            }
            self.line.extend_from_slice(&buf[..take]);
            self.reader.consume(take);
            if done {
                self.line.pop();
                return Ok(Some(std::mem::take(&mut self.line)));
            }
        }
    }

    /// The next line without its LF or CRLF. Bytes that are not UTF-8 read as U+FFFD: failing here, as
    /// `tokio::io::Lines` does, would end the output, and every turn on it, for one bad byte.
    pub async fn next_line(&mut self) -> std::io::Result<Option<String>> {
        let Some(mut line) = self.next_bytes().await? else {
            return Ok(None);
        };
        if line.last() == Some(&b'\r') {
            line.pop();
        }
        Ok(Some(String::from_utf8(line).unwrap_or_else(|e| {
            String::from_utf8_lossy(e.as_bytes()).into_owned()
        })))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::AsyncWriteExt;

    #[tokio::test]
    async fn lines_read_whole_past_bad_bytes_and_one_past_the_limit_fails() {
        let mut l = lines(&b"one\r\ntwo\n\nthree"[..]);
        assert_eq!(l.next_line().await.unwrap().as_deref(), Some("one"));
        assert_eq!(l.next_line().await.unwrap().as_deref(), Some("two"));
        assert_eq!(l.next_line().await.unwrap().as_deref(), Some(""));
        assert_eq!(l.next_line().await.unwrap().as_deref(), Some("three"));
        assert_eq!(l.next_line().await.unwrap(), None);

        // Bytes that are not UTF-8 spoil only their own characters, and the lines after them are still read.
        let mut l = lines(&b"\xff\xfe\n{\"text\":\"a\xffb\"}\r\nlast"[..]);
        assert_eq!(
            l.next_line().await.unwrap().as_deref(),
            Some("\u{fffd}\u{fffd}")
        );
        assert_eq!(
            l.next_line().await.unwrap().as_deref(),
            Some("{\"text\":\"a\u{fffd}b\"}")
        );
        assert_eq!(l.next_line().await.unwrap().as_deref(), Some("last"));

        // A record exactly at the limit is read; one byte more fails, without holding what was read.
        let (mut w, r) = tokio::io::duplex(1 << 16);
        let mut l = lines(r);
        l.limit = 100_000;
        let writer = tokio::spawn(async move {
            w.write_all(&[b'a'; 100_000]).await.unwrap();
            w.write_all(b"\n").await.unwrap();
            w.write_all(&[b'b'; 100_001]).await.unwrap();
            w.write_all(b"\n").await.unwrap();
        });
        assert_eq!(l.next_bytes().await.unwrap().unwrap().len(), 100_000);
        let err = l.next_bytes().await.unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::InvalidData);
        assert_eq!(l.line.capacity(), 0);
        // The rest of that line is never read as a line of its own.
        assert!(l.next_bytes().await.is_err());
        writer.abort();
    }
}
