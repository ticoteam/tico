//! `state-<id>/runner.sqlite`: the durable outbox and session references, the same file and schema as
//! `runner_support/state.py` (the Python side jobs' store). Tables and columns are only ever added, so an older runner can still read it.

use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};

const UNFINISHED: &str = "SELECT id, payload, phase, completion FROM attempts \
    WHERE phase NOT IN ('synced','historical')";

pub const SCHEMA: &str = "
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS attempts(
      id TEXT PRIMARY KEY, payload TEXT NOT NULL, phase TEXT NOT NULL,
      completion TEXT, ack INTEGER NOT NULL DEFAULT 0);
    -- Heartbeats only need unfinished rows. A constant key preserves rowid order.
    CREATE INDEX IF NOT EXISTS attempts_unfinished ON attempts(1)
      WHERE phase NOT IN ('synced','historical');
    CREATE TABLE IF NOT EXISTS attempt_stderr(
      attempt_id TEXT PRIMARY KEY, tail TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
      uploaded INTEGER NOT NULL DEFAULT 0, updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS attempt_failed_tools(
      attempt_id TEXT NOT NULL, item_id TEXT NOT NULL, detail TEXT NOT NULL,
      uploaded INTEGER NOT NULL DEFAULT 0, updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY(attempt_id,item_id));
    CREATE TABLE IF NOT EXISTS events(
      attempt_id TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL,
      payload TEXT NOT NULL, PRIMARY KEY(attempt_id,seq));
    -- What a finished turn still has to do once the hub has its result (execute/after.rs); gone when it is done.
    CREATE TABLE IF NOT EXISTS attempt_owed(
      attempt_id TEXT PRIMARY KEY, owed TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sessions(
      bot TEXT NOT NULL, conversation TEXT NOT NULL, runtime TEXT NOT NULL,
      thread TEXT NOT NULL, PRIMARY KEY(bot,conversation,runtime));
    CREATE TABLE IF NOT EXISTS inputs(
      attempt_id TEXT NOT NULL, message_id TEXT NOT NULL, phase TEXT NOT NULL,
      PRIMARY KEY(attempt_id,message_id));
    CREATE TABLE IF NOT EXISTS session_epochs(
      bot TEXT NOT NULL, conversation_id TEXT NOT NULL, session TEXT NOT NULL,
      epoch INTEGER NOT NULL, PRIMARY KEY(bot,conversation_id,session));
    CREATE TABLE IF NOT EXISTS session_cursors(
      thread TEXT PRIMARY KEY, message TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS session_repo_rules(
      thread TEXT PRIMARY KEY, digest TEXT NOT NULL);
    -- No longer written (sessions are never rotated by size); kept so an older runner on this file still finds it.
    CREATE TABLE IF NOT EXISTS session_sizes(
      thread TEXT PRIMARY KEY, turns INTEGER NOT NULL, last_input INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS import_cursors(
      source TEXT PRIMARY KEY, cursor TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS imports(
      source TEXT NOT NULL, external_id TEXT NOT NULL, phase TEXT NOT NULL,
      meeting_id TEXT, PRIMARY KEY(source,external_id));
    CREATE TABLE IF NOT EXISTS left_out_reported(
      bot TEXT NOT NULL, path TEXT NOT NULL, stamp TEXT NOT NULL, PRIMARY KEY(bot,path));
    CREATE TABLE IF NOT EXISTS close_transcript_pending(
      resource_type TEXT NOT NULL, external_id TEXT NOT NULL,
      created TEXT NOT NULL, last_checked TEXT NOT NULL,
      PRIMARY KEY(resource_type,external_id));
";

/// Event-write transactions this process has run (test builds only): a bench counts a drain's commits with it.
#[cfg(test)]
pub static APPENDS: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

/// Clones share one connection, so a clone can carry a call to the blocking pool (`State::off`).
#[derive(Clone)]
pub struct State {
    pub directory: PathBuf,
    conn: Arc<Mutex<Connection>>,
    /// A second connection for reading the outbox to upload it (`pending_after`). Under WAL a reader does not wait for the
    /// writer, so an upload's read does not queue behind every turn's appends and their fsyncs on `conn`.
    reader: Arc<Mutex<Connection>>,
    /// The event rows written since this process started and not yet acknowledged, summed in memory for
    /// crate::upload_pace, so pacing a turn's uploads never waits on this connection or its fsyncs.
    pub outbox: Arc<crate::upload_pace::Outbox>,
}

#[derive(Debug, Clone)]
pub struct Unfinished {
    pub id: String,
    pub payload: String,
    phase: String,
    pub completion: Option<String>,
}

impl Unfinished {
    fn read(row: &rusqlite::Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            id: row.get(0)?,
            payload: row.get(1)?,
            phase: row.get(2)?,
            completion: row.get(3)?,
        })
    }

    pub fn start_confirmed(&self) -> bool {
        self.phase != "claimed"
    }
}

/// The first 100 events of `aid` past both its stored ack and `acked`.
fn pending_rows(c: &Connection, aid: &str, acked: i64) -> rusqlite::Result<Vec<Value>> {
    let mut stmt = c.prepare_cached(
        "SELECT e.seq, e.kind, e.payload FROM events e JOIN attempts a ON a.id=e.attempt_id \
         WHERE e.attempt_id=? AND e.seq>max(a.ack,?) ORDER BY e.seq LIMIT 100",
    )?;
    let rows = stmt.query_map(params![aid, acked], |r| {
        let seq: i64 = r.get(0)?;
        let kind: String = r.get(1)?;
        let payload: String = r.get(2)?;
        Ok(json!({"seq": seq, "kind": kind, "payload": serde_json::from_str::<Value>(&payload).unwrap_or(Value::Null)}))
    })?;
    rows.collect()
}

/// The server has every synced run, and nothing reads one here again: the newest KEEP_RUNS stay for a look by hand, and
/// each finished run removes up to FORGET_AT_ONCE older ones, so a long history goes without holding the turns' writes.
/// A run the server refused (`historical`) is kept: this computer has the only copy.
const KEEP_RUNS: i64 = 200;
const FORGET_AT_ONCE: i64 = 3;

fn forget_old_runs(c: &mut Connection) -> rusqlite::Result<()> {
    let tx = c.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    let old: Vec<String> = tx
        .prepare_cached(
            "SELECT id FROM attempts WHERE phase='synced' \
             AND rowid<=(SELECT max(rowid) FROM attempts)-? ORDER BY rowid LIMIT ?",
        )?
        .query_map([KEEP_RUNS, FORGET_AT_ONCE], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    for id in old {
        tx.execute("DELETE FROM events WHERE attempt_id=?", [&id])?;
        tx.execute("DELETE FROM inputs WHERE attempt_id=?", [&id])?;
        tx.execute("DELETE FROM attempt_owed WHERE attempt_id=?", [&id])?;
        tx.execute("DELETE FROM attempts WHERE id=?", [&id])?;
    }
    tx.commit()
}

/// Gives the disk back what forgotten runs left empty, once that is most of the file. Only at start: it holds the file,
/// for about as long as copying what is left takes.
fn shrink(c: &Connection) -> rusqlite::Result<()> {
    let pages = |name: &str| c.pragma_query_value(None, name, |r| r.get::<_, i64>(0));
    if pages("freelist_count")? * 2 > pages("page_count")? {
        c.execute_batch("VACUUM")?;
    }
    Ok(())
}

/// `completion` with the attempt's last event's number, which the hub checks it has every event by.
fn result(c: &Connection, aid: &str, completion: &Map<String, Value>) -> rusqlite::Result<Value> {
    let seq: i64 = c.query_row(
        "SELECT coalesce(max(seq),0) FROM events WHERE attempt_id=?",
        params![aid],
        |r| r.get(0),
    )?;
    let mut done = completion.clone();
    done.insert("last_seq".into(), Value::from(seq));
    Ok(Value::Object(done))
}

fn sql(e: rusqlite::Error) -> String {
    format!("runner.sqlite: {e}")
}

impl State {
    pub fn open(directory: &Path) -> Result<State, String> {
        std::fs::create_dir_all(directory)
            .map_err(|e| format!("cannot create {}: {e}", directory.display()))?;
        // 0700, or under isolation the layout bots can traverse to their gh shim (crate::isolation::protect_state).
        crate::isolation::protect_state(directory).map_err(|e| e.to_string())?;
        let path = directory.join("runner.sqlite");
        std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .mode(0o600)
            .open(&path)
            .map_err(|e| e.to_string())?;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
            .map_err(|e| e.to_string())?;
        let conn = Connection::open(&path).map_err(sql)?;
        conn.busy_timeout(std::time::Duration::from_secs(10))
            .map_err(sql)?;
        conn.execute_batch(SCHEMA).map_err(sql)?;
        conn.execute_batch("PRAGMA synchronous=FULL;")
            .map_err(sql)?;
        let _ = shrink(&conn);
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))
            .map_err(|e| e.to_string())?;
        let reader = Connection::open(&path).map_err(sql)?;
        reader
            .busy_timeout(std::time::Duration::from_secs(10))
            .map_err(sql)?;
        reader.execute_batch("PRAGMA query_only=ON;").map_err(sql)?;
        Ok(State {
            directory: directory.to_path_buf(),
            conn: Arc::new(Mutex::new(conn)),
            reader: Arc::new(Mutex::new(reader)),
            outbox: Arc::default(),
        })
    }

    /// A call from async code, run on the blocking pool: the connection's lock, a busy database and each commit's
    /// fsync then hold a blocking thread, not one of the runtime's two async workers.
    pub async fn off<T: Send + 'static>(&self, f: impl FnOnce(&State) -> T + Send + 'static) -> T {
        let state = self.clone();
        crate::util::off_worker(move || f(&state)).await
    }

    /// `append` from async code, on the blocking pool (`off`).
    pub async fn append_off(
        &self,
        aid: &str,
        kind: &'static str,
        payload: Value,
    ) -> Result<i64, String> {
        let aid = aid.to_string();
        self.off(move |s| s.append(&aid, kind, &payload)).await
    }

    /// `input_phase` from async code, on the blocking pool (`off`).
    pub async fn input_phase_off(
        &self,
        aid: &str,
        mid: &str,
        phase: Option<&'static str>,
    ) -> Result<Option<String>, String> {
        let (aid, mid) = (aid.to_string(), mid.to_string());
        self.off(move |s| s.input_phase(&aid, &mid, phase)).await
    }

    /// One use of the shared connection (the files outbox keeps its own tables in it).
    pub(crate) fn with<T>(
        &self,
        f: impl FnOnce(&mut Connection) -> rusqlite::Result<T>,
    ) -> Result<T, String> {
        let mut conn = self.conn.lock().unwrap_or_else(|p| p.into_inner());
        f(&mut conn).map_err(sql)
    }

    /// The claim, as it is needed after a restart. The attempt's own token and its payer's credential are for the
    /// running turn alone: recovery uses this computer's token, so neither is written to the disk.
    pub fn record(&self, attempt: &Value) -> Result<(), String> {
        let id = attempt["id"].as_str().unwrap_or_default().to_string();
        let mut receipt = attempt.clone();
        if let Some(fields) = receipt.as_object_mut() {
            fields.remove("attempt_credential");
            fields.remove("token");
        }
        let payload = receipt.to_string();
        self.with(|c| {
            c.execute(
                "INSERT OR IGNORE INTO attempts(id,payload,phase) VALUES(?,?,'claimed')",
                params![id, payload],
            )
            .map(|_| ())
        })
    }

    pub fn input_phase(
        &self,
        aid: &str,
        mid: &str,
        phase: Option<&str>,
    ) -> Result<Option<String>, String> {
        self.with(|c| {
            if let Some(p) = phase {
                c.execute(
                    "INSERT INTO inputs VALUES(?,?,?) ON CONFLICT(attempt_id,message_id) DO UPDATE SET phase=excluded.phase",
                    params![aid, mid, p],
                )?;
            }
            c.query_row("SELECT phase FROM inputs WHERE attempt_id=? AND message_id=?", params![aid, mid], |r| r.get(0)).optional()
        })
    }

    /// A run the server has (`synced`) also lets a few old ones go (`forget_old_runs`). One it refused (`historical`)
    /// owes nothing: another computer may have done its work by now.
    pub fn phase(&self, aid: &str, phase: &str) -> Result<(), String> {
        self.with(|c| {
            c.execute(
                "UPDATE attempts SET phase=? WHERE id=?",
                params![phase, aid],
            )?;
            if phase == "synced" {
                // Its row says synced either way: what stays is tried again after the next run.
                let _ = forget_old_runs(c);
            } else if phase == "historical" {
                c.execute("DELETE FROM attempt_owed WHERE attempt_id=?", [aid])?;
            }
            Ok(())
        })
    }

    pub fn stderr(&self, aid: &str, tail: &str) -> Result<(), String> {
        self.with(|c| {
            c.execute("DELETE FROM attempt_stderr WHERE updated < datetime('now','-7 days')", [])?;
            c.execute("INSERT INTO attempt_stderr(attempt_id,tail) VALUES(?,?) ON CONFLICT(attempt_id) DO UPDATE SET tail=excluded.tail,revision=revision+1,updated=CURRENT_TIMESTAMP WHERE tail<>excluded.tail", params![aid, tail])?;
            Ok(())
        })
    }

    pub fn pending_stderr(&self, aid: Option<&str>) -> Result<Vec<(String, String, i64)>, String> {
        self.with(|c| {
            let mut q = c.prepare("SELECT attempt_id,tail,revision FROM attempt_stderr WHERE uploaded<revision AND (? IS NULL OR attempt_id=?) ORDER BY updated,attempt_id LIMIT 100")?;
            let rows = q.query_map(params![aid, aid], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
            rows.collect()
        })
    }

    pub fn stderr_sent(&self, aid: &str, revision: i64) -> Result<(), String> {
        self.with(|c| {
            c.execute(
                "UPDATE attempt_stderr SET uploaded=max(uploaded,?) WHERE attempt_id=?",
                params![revision, aid],
            )
            .map(|_| ())
        })
    }

    /// A failed tool call's scrubbed detail (crate::run_diagnostics::failed_tool), kept until the hub has it; a run
    /// keeps its newest FAILED_KEPT.
    pub fn failed_tool(&self, aid: &str, detail: &Value) -> Result<(), String> {
        let item = crate::util::text_of(&detail["item_id"]);
        let text = detail.to_string();
        self.with(|c| {
            c.execute("DELETE FROM attempt_failed_tools WHERE updated < datetime('now','-7 days')", [])?;
            c.execute("INSERT INTO attempt_failed_tools(attempt_id,item_id,detail) VALUES(?,?,?) ON CONFLICT(attempt_id,item_id) DO UPDATE SET detail=excluded.detail,uploaded=0,updated=CURRENT_TIMESTAMP", params![aid, item, text])?;
            c.execute(
                "DELETE FROM attempt_failed_tools WHERE attempt_id=? AND rowid NOT IN (SELECT rowid FROM attempt_failed_tools WHERE attempt_id=? ORDER BY rowid DESC LIMIT ?)",
                params![aid, aid, crate::run_diagnostics::FAILED_KEPT as i64],
            )?;
            Ok(())
        })
    }

    /// Failed calls the hub does not have yet, by run: (run, [(call, detail)]).
    pub fn pending_failed_tools(
        &self,
        aid: Option<&str>,
    ) -> Result<Vec<(String, Vec<(String, Value)>)>, String> {
        let rows: Vec<(String, String, String)> = self.with(|c| {
            let mut q = c.prepare("SELECT attempt_id,item_id,detail FROM attempt_failed_tools WHERE uploaded=0 AND (? IS NULL OR attempt_id=?) ORDER BY attempt_id,rowid LIMIT 200")?;
            let rows = q.query_map(params![aid, aid], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
            rows.collect()
        })?;
        let mut out: Vec<(String, Vec<(String, Value)>)> = vec![];
        for (run, item, detail) in rows {
            let detail = serde_json::from_str(&detail).unwrap_or(Value::Null);
            match out.last_mut() {
                Some((last, calls)) if *last == run => calls.push((item, detail)),
                _ => out.push((run, vec![(item, detail)])),
            }
        }
        Ok(out)
    }

    pub fn failed_tools_sent(&self, aid: &str, items: &[String]) -> Result<(), String> {
        self.with(|c| {
            for item in items {
                c.execute(
                    "UPDATE attempt_failed_tools SET uploaded=1 WHERE attempt_id=? AND item_id=?",
                    params![aid, item],
                )?;
            }
            Ok(())
        })
    }

    pub fn append(&self, aid: &str, kind: &str, payload: &Value) -> Result<i64, String> {
        let text = payload.to_string();
        #[cfg(test)]
        APPENDS.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        self.with(|c| {
            let tx = c.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let seq: i64 = tx.query_row(
                "SELECT coalesce(max(seq),0)+1 FROM events WHERE attempt_id=?",
                params![aid],
                |r| r.get(0),
            )?;
            tx.execute(
                "INSERT INTO events VALUES(?,?,?,?)",
                params![aid, seq, kind, text],
            )?;
            tx.commit()?;
            self.outbox.wrote(aid, seq, [(kind, text.len())]);
            Ok(seq)
        })
    }

    /// Several event rows for one attempt in one transaction, numbered on from its last seq in the order given: one
    /// `max(seq)` read and one commit. All or nothing: a row that fails leaves the outbox as it was. `rows` are
    /// (kind, JSON payload) pairs, stored as `append` stores them.
    pub fn append_batch(&self, aid: &str, rows: &[(String, String)]) -> Result<(), String> {
        if rows.is_empty() {
            return Ok(());
        }
        #[cfg(test)]
        APPENDS.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        self.with(|c| {
            let tx = c.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let first: i64 = tx.query_row(
                "SELECT coalesce(max(seq),0)+1 FROM events WHERE attempt_id=?",
                params![aid],
                |r| r.get(0),
            )?;
            {
                let mut insert = tx.prepare_cached("INSERT INTO events VALUES(?,?,?,?)")?;
                for (offset, (kind, text)) in rows.iter().enumerate() {
                    insert.execute(params![aid, first + offset as i64, kind, text])?;
                }
            }
            tx.commit()?;
            self.outbox.wrote(
                aid,
                first,
                rows.iter().map(|(kind, text)| (kind.as_str(), text.len())),
            );
            Ok(())
        })
    }

    /// At most 100 events past the server's ack, oldest first, as the events endpoint takes them.
    pub fn pending(&self, aid: &str) -> Result<Vec<Value>, String> {
        self.with(|c| pending_rows(c, aid, 0))
    }

    /// `pending` on the reader connection, after `acked` too (an ack the server gave that is not stored yet).
    pub fn pending_after(&self, aid: &str, acked: i64) -> Result<Vec<Value>, String> {
        let c = self.reader.lock().unwrap_or_else(|p| p.into_inner());
        pending_rows(&c, aid, acked).map_err(sql)
    }

    /// The attempt's newest recorded seq (0 before its first event).
    #[cfg(test)]
    pub fn last_seq(&self, aid: &str) -> Result<i64, String> {
        self.with(|c| {
            c.query_row(
                "SELECT coalesce(max(seq),0) FROM events WHERE attempt_id=?",
                params![aid],
                |r| r.get(0),
            )
        })
    }

    /// Records the hub's ack without waiting for the disk, so an upload's receipt does not hold up the turns' appends
    /// behind an fsync. A runner that dies keeps it. A power cut may lose it, and then those events are sent again and
    /// the hub skips them. The next synced commit writes out the whole log, this ack included, so nothing stored after
    /// it can outlive it.
    pub fn ack(&self, aid: &str, seq: i64) -> Result<(), String> {
        self.with(|c| {
            c.execute_batch("PRAGMA synchronous=NORMAL;")?;
            let stored = c
                .prepare_cached("UPDATE attempts SET ack=?1 WHERE id=?2 AND ack<?1")
                .and_then(|mut update| update.execute(params![seq, aid]));
            // Whatever the update did, every other write on this connection is synced.
            c.execute_batch("PRAGMA synchronous=FULL;")?;
            stored.map(|_| ())
        })?;
        self.outbox.acked(aid, seq);
        Ok(())
    }

    /// Save a turn's result with what it still `owes` once the hub has it, in one transaction: a runner that dies at any
    /// moment after this can do both.
    pub fn finish(
        &self,
        aid: &str,
        completion: &Map<String, Value>,
        owed: Option<&str>,
    ) -> Result<Value, String> {
        self.with(|c| {
            let tx = c.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let done = result(&tx, aid, completion)?;
            tx.execute(
                "UPDATE attempts SET phase='uploading',completion=? WHERE id=?",
                params![done.to_string(), aid],
            )?;
            if let Some(owed) = owed {
                tx.execute(
                    "INSERT OR REPLACE INTO attempt_owed VALUES(?,?)",
                    params![aid, owed],
                )?;
            }
            tx.commit()?;
            Ok(done)
        })
    }

    /// The result `finish` could not save, read without writing: a full disk does not keep it from the hub.
    pub fn unsaved(&self, aid: &str, completion: &Map<String, Value>) -> Result<Value, String> {
        let c = self.reader.lock().unwrap_or_else(|p| p.into_inner());
        result(&c, aid, completion).map_err(sql)
    }

    /// What `aid` still owes.
    pub fn owed(&self, aid: &str) -> Result<Option<String>, String> {
        self.with(|c| {
            c.query_row(
                "SELECT owed FROM attempt_owed WHERE attempt_id=?",
                [aid],
                |r| r.get(0),
            )
            .optional()
        })
    }

    /// The runs the hub has the result of and that still owe something, oldest first: (id, claim, owed).
    pub fn owing(&self) -> Result<Vec<(String, String, String)>, String> {
        self.with(|c| {
            let mut stmt = c.prepare(
                "SELECT a.id, a.payload, o.owed FROM attempt_owed o JOIN attempts a ON a.id=o.attempt_id \
                 WHERE a.phase='synced' ORDER BY a.rowid",
            )?;
            let rows = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
            rows.collect()
        })
    }

    /// The claims recorded after `aid`'s.
    pub fn claimed_after(&self, aid: &str) -> Result<Vec<String>, String> {
        self.with(|c| {
            let mut stmt = c.prepare(
                "SELECT payload FROM attempts WHERE rowid>(SELECT rowid FROM attempts WHERE id=?)",
            )?;
            let rows = stmt.query_map([aid], |r| r.get(0))?;
            rows.collect()
        })
    }

    /// `aid` owes nothing more.
    pub fn paid(&self, aid: &str) -> Result<(), String> {
        self.with(|c| {
            c.execute("DELETE FROM attempt_owed WHERE attempt_id=?", [aid])
                .map(|_| ())
        })
    }

    /// The result recovery sends for `aid`, read again now rather than from an earlier listing: the one saved,
    /// or an interrupted one saved in the same transaction when there is none. None once it is synced or
    /// historical. A turn that finished after the listing keeps its own result.
    pub fn recovery(
        &self,
        aid: &str,
        text: &str,
        burst_unpublished: bool,
    ) -> Result<Option<Value>, String> {
        self.with(|c| {
            let tx = c.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let row: Option<(String, Option<String>)> = tx
                .query_row(
                    "SELECT phase, completion FROM attempts WHERE id=?",
                    params![aid],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let done = match row {
                None => None,
                Some((phase, _)) if phase == "synced" || phase == "historical" => None,
                Some((_, Some(saved))) => Some(serde_json::from_str(&saved).unwrap_or(Value::Null)),
                Some((_, None)) => {
                    let seq: i64 = tx.query_row(
                        "SELECT coalesce(max(seq),0) FROM events WHERE attempt_id=?",
                        params![aid],
                        |r| r.get(0),
                    )?;
                    let mut done = json!({"outcome": "interrupted", "text": text, "last_seq": seq});
                    if burst_unpublished {
                        done["burst_checkout"] = json!("unpublished");
                    }
                    tx.execute(
                        "UPDATE attempts SET phase='uploading',completion=? WHERE id=?",
                        params![done.to_string(), aid],
                    )?;
                    Some(done)
                }
            };
            tx.commit()?;
            Ok(done)
        })
    }

    pub fn unfinished(&self) -> Result<Vec<Unfinished>, String> {
        self.with(|c| {
            let mut stmt = c.prepare(UNFINISHED)?;
            let rows = stmt.query_map([], Unfinished::read)?;
            rows.collect()
        })
    }

    pub fn unfinished_attempt(&self, aid: &str) -> Result<Option<Unfinished>, String> {
        self.with(|c| {
            c.query_row(
                "SELECT id, payload, phase, completion FROM attempts WHERE id=? AND phase NOT IN ('synced','historical')",
                [aid],
                Unfinished::read,
            ).optional()
        })
    }

    /// The files in `files` (path, stamp) not yet reported for this bot at that stamp; remembers them all, and
    /// forgets a file gone from the list so it is reported again if it comes back. What keeps a checkout's commits from
    /// being pushed is kept the same way, under the checkout's path instead of a bot.
    pub fn unreported(&self, bot: &str, files: &[(String, String)]) -> Result<Vec<String>, String> {
        self.report(bot, files, true)
    }

    /// `unreported`, and whether `files` is the whole list: only then is one gone from it forgotten.
    pub fn report(
        &self,
        bot: &str,
        files: &[(String, String)],
        whole: bool,
    ) -> Result<Vec<String>, String> {
        self.with(|c| {
            let tx = c.transaction()?;
            let seen: std::collections::HashMap<String, String> = {
                let mut q = tx.prepare("SELECT path,stamp FROM left_out_reported WHERE bot=?")?;
                let rows = q.query_map([bot], |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
                })?;
                rows.collect::<rusqlite::Result<_>>()?
            };
            for path in seen
                .keys()
                .filter(|p| whole && !files.iter().any(|(f, _)| f == *p))
            {
                tx.execute(
                    "DELETE FROM left_out_reported WHERE bot=? AND path=?",
                    (bot, path),
                )?;
            }
            for (path, stamp) in files {
                tx.execute(
                    "INSERT OR REPLACE INTO left_out_reported VALUES(?,?,?)",
                    (bot, path, stamp),
                )?;
            }
            tx.commit()?;
            Ok(files
                .iter()
                .filter(|(p, s)| seen.get(p) != Some(s))
                .map(|(p, _)| p.clone())
                .collect())
        })
    }

    pub fn session(
        &self,
        bot: &str,
        conversation: &str,
        runtime: &str,
    ) -> Result<Option<String>, String> {
        self.with(|c| {
            c.query_row(
                "SELECT thread FROM sessions WHERE bot=? AND conversation=? AND runtime=?",
                params![bot, conversation, runtime],
                |r| r.get(0),
            )
            .optional()
        })
    }

    pub fn save_session(
        &self,
        bot: &str,
        conversation: &str,
        runtime: &str,
        thread: &str,
    ) -> Result<(), String> {
        self.with(|c| {
            c.execute(
                "INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)",
                params![bot, conversation, runtime, thread],
            )
            .map(|_| ())
        })
    }

    /// Drop a failed provider thread without deleting a newer replacement.
    pub fn forget_session(
        &self,
        bot: &str,
        conversation: &str,
        runtime: &str,
        thread: &str,
    ) -> Result<(), String> {
        self.with(|c| {
            c.execute(
                "DELETE FROM sessions WHERE bot=? AND conversation=? AND runtime=? AND thread=?",
                params![bot, conversation, runtime, thread],
            )
            .map(|_| ())
        })
    }

    /// The computer fence clears stale primary and side threads together, independently of a person's Clear.
    pub fn fence_session(
        &self,
        bot: &str,
        session: &str,
        fence: Option<i64>,
    ) -> Result<(), String> {
        if let Some(epoch) = fence {
            self.epoch_moved(bot, "\0computer", session, epoch)?;
        }
        Ok(())
    }

    /// Whether the Hub cleared this session since it last ran here: its epoch moved (backend/execution.py
    /// `bot_session_epoch` for the bot's shared thread, recorded for conversation "", and `session_epoch` for any
    /// other). Then the session's threads are dropped, in the same transaction that records the new epoch, so a turn
    /// that dies before its new thread is saved still starts fresh on the retry.
    /// A session seen for the first time at epoch 0 was never cleared and resumes. Seen first at a later epoch,
    /// a Clear may have come after its saved thread (one clicked after an upgrade, before the first turn on this
    /// runner): that thread is dropped once, a cold turn rather than a lost Clear.
    pub fn epoch_moved(
        &self,
        bot: &str,
        conversation_id: &str,
        session: &str,
        epoch: i64,
    ) -> Result<bool, String> {
        self.with(|c| {
            let tx = c.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let seen: Option<i64> = tx
                .query_row(
                    "SELECT epoch FROM session_epochs WHERE bot=? AND conversation_id=? AND session=?",
                    params![bot, conversation_id, session],
                    |r| r.get(0),
                )
                .optional()?;
            // The conversation's own threads and its side sessions (crate::continuity::side_session).
            let side = format!("{session}{}", crate::continuity::SIDE_MARK);
            let clear = "DELETE FROM sessions WHERE bot=?1 AND (conversation=?2 OR substr(conversation, 1, length(?3))=?3)";
            let moved = match seen {
                Some(e) => e != epoch && tx.execute(clear, params![bot, session, side]).map(|_| true)?,
                None => epoch != 0 && tx.execute(clear, params![bot, session, side])? > 0,
            };
            if seen != Some(epoch) {
                tx.execute("INSERT OR REPLACE INTO session_epochs VALUES(?,?,?,?)", params![bot, conversation_id, session, epoch])?;
            }
            tx.commit()?;
            Ok(moved)
        })
    }

    pub fn cursor(&self, thread: &str, message: Option<&str>) -> Result<Option<String>, String> {
        self.with(|c| {
            if let Some(m) = message {
                c.execute(
                    "INSERT OR REPLACE INTO session_cursors VALUES(?,?)",
                    params![thread, m],
                )?;
            }
            c.query_row(
                "SELECT message FROM session_cursors WHERE thread=?",
                params![thread],
                |r| r.get(0),
            )
            .optional()
        })
    }

    /// What a thread was last given under `thread` in session_repo_rules (state.py repo_rules): the repo-rules
    /// digest, or under `goal:<thread>` the task goal revision it holds (runner/goals.py task_goal_set).
    pub fn repo_rules(&self, thread: &str, digest: Option<&str>) -> Result<Option<String>, String> {
        self.with(|c| {
            if let Some(d) = digest {
                c.execute(
                    "INSERT OR REPLACE INTO session_repo_rules VALUES(?,?)",
                    params![thread, d],
                )?;
            }
            c.query_row(
                "SELECT digest FROM session_repo_rules WHERE thread=?",
                params![thread],
                |r| r.get(0),
            )
            .optional()
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp() -> PathBuf {
        std::env::temp_dir().join(format!("tico-state-{}", uuid::Uuid::new_v4()))
    }

    #[test]
    fn a_session_clear_and_computer_fence_drop_only_affected_threads() {
        let state = State::open(&temp()).unwrap();
        state.save_session("ops", "bot", "claude", "t-old").unwrap();
        state.save_session("ops", "bot", "codex", "x-old").unwrap();
        state
            .save_session("ops", "task:t1", "claude", "t-task")
            .unwrap();
        // First sight at epoch 0 (never cleared) is only recorded; the same epoch again resumes.
        assert!(!state.epoch_moved("ops", "", "bot", 0).unwrap());
        assert!(!state.epoch_moved("ops", "", "bot", 0).unwrap());
        assert_eq!(
            state.session("ops", "bot", "claude").unwrap().as_deref(),
            Some("t-old")
        );
        // A Clear in any direct chat moves the bot's epoch: the shared thread goes, for every runtime; the task's stays.
        assert!(state.epoch_moved("ops", "", "bot", 1).unwrap());
        assert_eq!(state.session("ops", "bot", "claude").unwrap(), None);
        assert_eq!(state.session("ops", "bot", "codex").unwrap(), None);
        assert_eq!(
            state
                .session("ops", "task:t1", "claude")
                .unwrap()
                .as_deref(),
            Some("t-task")
        );
        // The new thread then resumes at that epoch.
        state.save_session("ops", "bot", "claude", "t-new").unwrap();
        assert!(!state.epoch_moved("ops", "", "bot", 1).unwrap());
        assert_eq!(
            state.session("ops", "bot", "claude").unwrap().as_deref(),
            Some("t-new")
        );
        // A computer fence changes independently of Clear and drops this session's side threads too.
        state
            .save_session("ops", "conversation:c-ana", "claude", "c-old")
            .unwrap();
        let side = crate::continuity::side_session("conversation:c-ana", "opus");
        state
            .save_session("ops", &side, "claude", "c-side")
            .unwrap();
        state
            .save_session("ops", "conversation:c-ana2", "claude", "c-other")
            .unwrap();
        assert!(!state
            .epoch_moved("ops", "c-ana", "conversation:c-ana", 0)
            .unwrap());
        let room = "conversation:c-ana";
        state.fence_session("ops", room, Some(0)).unwrap();
        assert!(state.session("ops", room, "claude").unwrap().is_some());
        state.fence_session("ops", room, Some(2)).unwrap();
        assert_eq!(
            state
                .session("ops", "conversation:c-ana", "claude")
                .unwrap(),
            None
        );
        assert_eq!(state.session("ops", &side, "claude").unwrap(), None);
        state.save_session("ops", room, "claude", "c-new").unwrap();
        state.fence_session("ops", room, None).unwrap();
        state.fence_session("ops", room, Some(2)).unwrap();
        assert!(!state.epoch_moved("ops", "c-ana", room, 0).unwrap());
        assert_eq!(
            state.session("ops", room, "claude").unwrap().as_deref(),
            Some("c-new")
        );
        assert_eq!(
            state
                .session("ops", "conversation:c-ana2", "claude")
                .unwrap()
                .as_deref(),
            Some("c-other")
        );
        assert_eq!(
            state.session("ops", "bot", "claude").unwrap().as_deref(),
            Some("t-new")
        );
        // Another bot's sessions are its own.
        state.save_session("cfo", "bot", "claude", "f-old").unwrap();
        assert!(!state.epoch_moved("cfo", "", "bot", 0).unwrap());
        assert!(state.epoch_moved("ops", "", "bot", 2).unwrap());
        assert_eq!(
            state.session("cfo", "bot", "claude").unwrap().as_deref(),
            Some("f-old")
        );
    }

    #[test]
    fn a_state_file_from_a_runner_that_counted_session_sizes_still_opens_and_keeps_its_sessions() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        state.save_session("ops", "bot", "claude", "t-old").unwrap();
        drop(state);
        let db = rusqlite::Connection::open(dir.join("runner.sqlite")).unwrap();
        db.execute(
            "INSERT INTO session_sizes(thread, turns, last_input) VALUES ('t-old', 3, 612000)",
            [],
        )
        .unwrap();
        drop(db);
        let state = State::open(&dir).unwrap();
        assert_eq!(
            state.session("ops", "bot", "claude").unwrap().as_deref(),
            Some("t-old")
        );
        state
            .forget_session("ops", "bot", "claude", "t-old")
            .unwrap();
        assert_eq!(state.session("ops", "bot", "claude").unwrap(), None);
    }

    #[test]
    fn a_clear_made_before_the_first_turn_on_this_runner_still_starts_a_new_thread() {
        let state = State::open(&temp()).unwrap();
        // Upgraded: a thread saved by an older runner, no epoch row, and the chat cleared since (epoch 1).
        state
            .save_session("ops", "bot", "claude", "t-before-upgrade")
            .unwrap();
        assert!(state.epoch_moved("ops", "", "bot", 1).unwrap());
        assert_eq!(state.session("ops", "bot", "claude").unwrap(), None);
        // Once: the new thread resumes at that epoch.
        state.save_session("ops", "bot", "claude", "t-new").unwrap();
        assert!(!state.epoch_moved("ops", "", "bot", 1).unwrap());
        assert_eq!(
            state.session("ops", "bot", "claude").unwrap().as_deref(),
            Some("t-new")
        );
        // First sight at a later epoch with no saved thread has nothing to drop.
        assert!(!state.epoch_moved("ops", "c-cara", "task:t9", 3).unwrap());
    }

    #[test]
    fn recovery_after_upgrade_skips_finished_history() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        state
            .with(|c| {
                c.execute_batch(
                    "DROP INDEX attempts_unfinished;
                     INSERT INTO attempts(id,payload,phase) VALUES
                     ('first','{}','running'),('sent','{}','synced'),
                     ('old','{}','historical'),('last','{}','claimed');",
                )
            })
            .unwrap();
        drop(state);
        let state = State::open(&dir).unwrap();
        let plan: String = state
            .with(|c| {
                c.query_row(&format!("EXPLAIN QUERY PLAN {UNFINISHED}"), [], |r| {
                    r.get(3)
                })
            })
            .unwrap();
        assert!(plan.contains("attempts_unfinished"), "{plan}");
        let rows = state.unfinished().unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].id, "first");
        assert_eq!(rows[1].id, "last");
        state.phase("first", "synced").unwrap();
        assert_eq!(state.unfinished().unwrap().len(), 1);
    }

    #[test]
    fn recovery_keeps_a_result_saved_after_the_listing() {
        let state = State::open(&temp()).unwrap();
        for id in ["done", "lost", "sent"] {
            state.record(&json!({"id": id})).unwrap();
        }
        let listed = state.unfinished().unwrap();
        assert_eq!(listed.len(), 3);
        // After the listing: one turn finishes on its own, one result reaches the server.
        state
            .finish(
                "done",
                json!({"outcome": "completed", "text": "hi"})
                    .as_object()
                    .unwrap(),
                None,
            )
            .unwrap();
        state.phase("sent", "synced").unwrap();
        let why = "Runner restarted during execution";
        assert_eq!(
            state.recovery("done", why, false).unwrap().unwrap()["outcome"],
            "completed"
        );
        assert_eq!(
            state.recovery("lost", why, false).unwrap().unwrap()["outcome"],
            "interrupted"
        );
        assert_eq!(
            state.recovery("lost", why, false).unwrap().unwrap()["outcome"],
            "interrupted"
        );
        assert!(state.recovery("sent", why, false).unwrap().is_none());
    }

    #[test]
    fn finished_runs_are_forgotten_a_few_at_a_time_and_their_space_goes_back_at_the_next_start() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        let text = "x".repeat(50_000);
        let kept = KEEP_RUNS as usize;
        for i in 0..kept * 3 {
            let id = format!("run-{i}");
            state.record(&json!({"id": id, "text": text})).unwrap();
            state.append(&id, "delta", &json!({"text": "hi"})).unwrap();
            state.input_phase(&id, "m-1", Some("done")).unwrap();
        }
        let phases = |sql: &str| state.with(|c| c.execute(sql, [])).unwrap();
        phases("UPDATE attempts SET phase='synced'");
        phases("UPDATE attempts SET phase='running' WHERE id='run-0'");
        phases("UPDATE attempts SET phase='historical' WHERE id='run-1'");
        let left = |state: &State| -> Vec<i64> {
            let count = |sql: &str| state.with(|c| c.query_row(sql, [], |r| r.get(0))).unwrap();
            vec![
                count("SELECT count(*) FROM attempts"),
                count("SELECT count(DISTINCT attempt_id) FROM events"),
                count("SELECT count(*) FROM inputs"),
            ]
        };
        let last = format!("run-{}", kept * 3 - 1);
        state.phase(&last, "synced").unwrap();
        assert_eq!(left(&state), vec![KEEP_RUNS * 3 - FORGET_AT_ONCE; 3]);
        for _ in 0..kept {
            state.phase(&last, "synced").unwrap();
        }
        // The newest stay, with the run still going and the one only this computer has.
        assert_eq!(left(&state), vec![KEEP_RUNS + 2; 3]);
        assert_eq!(state.unfinished().unwrap()[0].id, "run-0");
        assert_eq!(state.append(&last, "delta", &json!({})).unwrap(), 2);

        let file = dir.join("runner.sqlite");
        drop(state);
        let before = std::fs::metadata(&file).unwrap().len();
        let state = State::open(&dir).unwrap();
        assert_eq!(left(&state), vec![KEEP_RUNS + 2; 3]);
        assert_eq!(state.unfinished().unwrap()[0].id, "run-0");
        drop(state);
        let after = std::fs::metadata(&file).unwrap().len();
        assert!(after * 2 < before, "{before} -> {after}");
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_claims_tokens_are_never_written_to_the_disk() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        state
            .record(
                &json!({"id": "a1", "bot": "ops", "token": "synthetic-attempt-token",
                "attempt_credential": {"env": {"KEY": "synthetic-payer-key"}}}),
            )
            .unwrap();
        assert!(state.unfinished().unwrap()[0].payload.contains("ops"));
        for file in std::fs::read_dir(&dir).unwrap() {
            let path = file.unwrap().path();
            let bytes = std::fs::read(&path).unwrap();
            let text = String::from_utf8_lossy(&bytes);
            assert!(!text.contains("synthetic-"), "{}", path.display());
        }
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn the_outbox_numbers_acks_and_finishes_like_the_python_store() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        state.record(&json!({"id": "a1", "bot": "ops"})).unwrap();
        state
            .record(&json!({"id": "a1", "bot": "changed"}))
            .unwrap();
        for i in 0..150 {
            assert_eq!(
                state.append("a1", "delta", &json!({"text": i})).unwrap(),
                i + 1
            );
        }
        let batch = state.pending("a1").unwrap();
        assert_eq!(
            (
                batch.len(),
                batch[0]["seq"].as_i64(),
                batch[99]["seq"].as_i64()
            ),
            (100, Some(1), Some(100))
        );
        state.ack("a1", 100).unwrap();
        state.ack("a1", 40).unwrap();
        assert_eq!(state.pending("a1").unwrap()[0]["seq"], 101);
        let done = json!({"outcome": "completed"});
        let done = state
            .finish("a1", done.as_object().unwrap(), Some("{}"))
            .unwrap();
        assert_eq!(done["last_seq"], 150);
        let rows = state.unfinished().unwrap();
        assert_eq!((rows.len(), rows[0].phase.as_str()), (1, "uploading"));
        assert!(rows[0].payload.contains("\"ops\""));
        assert!(
            state.owing().unwrap().is_empty(),
            "the hub has no result yet"
        );
        state.phase("a1", "synced").unwrap();
        assert!(state.unfinished().unwrap().is_empty());
        assert_eq!(state.owing().unwrap().len(), 1);
        state.paid("a1").unwrap();
        assert!(state.owing().unwrap().is_empty());
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn an_ack_outlives_the_runner_and_leaves_every_other_write_synced() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        let synced = |state: &State| {
            state
                .with(|c| c.pragma_query_value(None, "synchronous", |r| r.get::<_, i64>(0)))
                .unwrap()
        };
        state.record(&json!({"id": "a1"})).unwrap();
        for n in 0..3 {
            state.append("a1", "delta", &json!({"text": n})).unwrap();
        }
        assert_eq!(synced(&state), 2, "FULL");
        // Notes the setting each ack is stored under.
        state
            .with(|c| {
                c.execute_batch(
                    "PRAGMA trusted_schema=ON; CREATE TABLE stored_under(synchronous); \
                     CREATE TRIGGER note_ack AFTER UPDATE OF ack ON attempts BEGIN \
                     INSERT INTO stored_under SELECT synchronous FROM pragma_synchronous; END;",
                )
            })
            .unwrap();
        state.ack("a1", 2).unwrap();
        let under = state
            .with(|c| {
                c.query_row(
                    "SELECT group_concat(synchronous) FROM stored_under",
                    [],
                    |r| r.get::<_, String>(0),
                )
            })
            .unwrap();
        assert_eq!(under, "1", "an ack is stored under NORMAL, with no fsync");
        assert_eq!(synced(&state), 2, "FULL after an ack");
        // The store refuses the next one: what it held stays, and so does the setting.
        state
            .with(|c| {
                c.execute_batch(
                    "CREATE TRIGGER refuse_ack BEFORE UPDATE OF ack ON attempts \
                     BEGIN SELECT RAISE(ABORT, 'planted failure'); END;",
                )
            })
            .unwrap();
        assert!(state.ack("a1", 3).is_err());
        assert_eq!(synced(&state), 2, "FULL after a refused ack");
        drop(state);
        let state = State::open(&dir).unwrap();
        assert_eq!(state.pending("a1").unwrap()[0]["seq"], 3);
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_batch_numbers_its_rows_on_from_the_last_seq_in_arrival_order() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        state.record(&json!({"id": "a1"})).unwrap();
        state.record(&json!({"id": "a2"})).unwrap();
        assert_eq!(
            state
                .append("a1", "delta", &json!({"text": "first"}))
                .unwrap(),
            1
        );
        let rows = vec![
            ("tool".to_string(), json!({"name": "ls"}).to_string()),
            ("delta".to_string(), json!({"text": "second"}).to_string()),
            (
                "message".to_string(),
                json!({"text": "third", "final": true}).to_string(),
            ),
        ];
        state.append_batch("a1", &rows).unwrap();
        state.append_batch("a1", &[]).unwrap();
        state
            .append("a2", "delta", &json!({"text": "other"}))
            .unwrap();
        let stored: Vec<(i64, String)> = state
            .with(|c| {
                let mut stmt =
                    c.prepare("SELECT seq, kind FROM events WHERE attempt_id = 'a1' ORDER BY seq")?;
                let rows =
                    stmt.query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?;
                rows.collect()
            })
            .unwrap();
        assert_eq!(
            stored,
            vec![
                (1, "delta".to_string()),
                (2, "tool".to_string()),
                (3, "delta".to_string()),
                (4, "message".to_string())
            ]
        );
        let batch = state.pending("a1").unwrap();
        assert_eq!(
            (
                batch[2]["payload"]["text"].as_str(),
                batch[3]["payload"]["final"].as_bool()
            ),
            (Some("second"), Some(true))
        );
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_batch_that_fails_takes_every_row_in_it() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        state.record(&json!({"id": "a1"})).unwrap();
        state
            .append("a1", "status", &json!({"yielded": "kept"}))
            .unwrap();
        // The store refuses one kind. The rows before it in the batch must not stay.
        state.with(|c| c.execute_batch("CREATE TRIGGER refuse_boom BEFORE INSERT ON events WHEN NEW.kind = 'boom' BEGIN SELECT RAISE(ABORT, 'planted failure'); END;")).unwrap();
        let rows = vec![
            ("delta".to_string(), json!({"text": "lost"}).to_string()),
            ("boom".to_string(), "{}".to_string()),
            ("delta".to_string(), "{}".to_string()),
        ];
        let err = state.append_batch("a1", &rows).unwrap_err();
        assert!(err.starts_with("runner.sqlite:"), "{err}");
        let kinds: Vec<String> = state
            .pending("a1")
            .unwrap()
            .iter()
            .map(|e| e["kind"].as_str().unwrap_or_default().to_string())
            .collect();
        assert_eq!(kinds, vec!["status".to_string()]);
        assert_eq!(state.append("a1", "delta", &json!({})).unwrap(), 2);
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn python_reads_what_rust_wrote() {
        let dir = temp();
        let state = State::open(&dir).unwrap();
        state.record(&json!({"id": "a2", "bot": "ops"})).unwrap();
        state
            .append("a2", "message", &json!({"text": "hi"}))
            .unwrap();
        state
            .save_session("ops", "bot", "claude", "thread-1")
            .unwrap();
        state
            .recovery("a2", "Runner restarted during execution", false)
            .unwrap();
        drop(state);
        let script = "import sqlite3,sys,json\nc=sqlite3.connect(sys.argv[1])\nprint(c.execute('pragma journal_mode').fetchone()[0])\nprint(json.loads(c.execute('select completion from attempts').fetchone()[0])['outcome'])\nprint(c.execute('select thread from sessions').fetchone()[0])\nprint(','.join(r[0] for r in c.execute(\"select name from sqlite_master where type='table' order by name\")))";
        let out = std::process::Command::new("python3")
            .args(["-c", script])
            .arg(dir.join("runner.sqlite"))
            .output()
            .unwrap();
        // Every table SCHEMA declares, by name, so a new table can't leave a stale count behind (#1244 did).
        let mut tables: Vec<&str> = SCHEMA
            .split("CREATE TABLE IF NOT EXISTS ")
            .skip(1)
            .map(|t| t.split('(').next().unwrap().trim())
            .collect();
        tables.sort();
        let tables = tables.join(",");
        assert_eq!(
            String::from_utf8_lossy(&out.stdout)
                .split_whitespace()
                .collect::<Vec<_>>(),
            ["wal", "interrupted", "thread-1", tables.as_str()]
        );
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn the_bundled_sqlite_is_the_release_the_images_ship() {
        // One SQLite everywhere: the images and CI build SQLITE_VERSION (docker/versions.env); rusqlite's `bundled`
        // feature compiles the release its libsqlite3-sys carries, so a pin bump needs a rusqlite bump too.
        let pin = include_str!("../../docker/versions.env")
            .lines()
            .find_map(|line| line.strip_prefix("SQLITE_VERSION="))
            .expect("docker/versions.env names SQLITE_VERSION");
        assert_eq!(
            rusqlite::version(),
            pin.trim(),
            "runner-rs bundles SQLite {}, docker/versions.env pins {}: bump rusqlite (libsqlite3-sys) to the release \
             that bundles the pin",
            rusqlite::version(),
            pin.trim()
        );
    }
}
