use super::*;
use std::ffi::OsStr;
use std::os::unix::fs::symlink;

struct Case {
    top: PathBuf,
    state: PathBuf,
    bot: PathBuf,
    folder: PathBuf,
}

impl Case {
    fn new() -> Self {
        let top = std::env::temp_dir().join(format!("watcher-{}", uuid::Uuid::new_v4()));
        let state = top.join("private");
        let bot = top.join("bot");
        let folder = bot.join(".state/stock");
        fs::create_dir_all(&folder).unwrap();
        Self {
            top,
            state,
            bot,
            folder,
        }
    }

    fn open(&self) -> io::Result<Option<Journal<'_>>> {
        Journal::open(&self.state, "demo", "stock", &self.bot)
    }

    fn begin(&self) -> Journal<'_> {
        self.open().unwrap().unwrap()
    }
}

impl Drop for Case {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.top);
    }
}

#[test]
fn restart_restores_only_unacknowledged_files_and_keeps_raw_names() {
    let case = Case::new();
    let cursor = case.folder.join(OsStr::from_bytes(b"cursor\xff"));
    let removed = case.folder.join("removed");
    let extra = case.folder.join("extra");
    fs::write(&cursor, [0, 255]).unwrap();
    fs::write(&removed, "old").unwrap();
    let first = case.begin();
    assert!(first.save(30).unwrap());
    let record = first.path.clone();
    private(&first.folder, 0o700).unwrap();
    private(&File::open(&record).unwrap(), 0o600).unwrap();
    fs::write(&cursor, "advanced").unwrap();
    fs::remove_file(&removed).unwrap();
    fs::write(&extra, "new").unwrap();
    drop(first); // the runner stopped without reporting

    let second = case.begin();
    assert!(!record.exists() && !extra.exists());
    assert_eq!(fs::read(&removed).unwrap(), b"old");
    assert_eq!(fs::read(&cursor).unwrap(), [0, 255]);
    let info = fs::metadata(&cursor).unwrap();
    assert_eq!(info.mode() & 0o777, 0o600);
    assert_eq!(info.uid(), fs::metadata(&case.folder).unwrap().uid());

    assert!(second.save(30).unwrap());
    fs::write(&cursor, "accepted").unwrap();
    second.clear().unwrap();
    drop(second);
    drop(case.begin());
    assert_eq!(fs::read(&cursor).unwrap(), b"accepted");
}

#[tokio::test]
async fn a_live_program_holds_off_recovery_but_a_stale_lock_file_does_not() {
    use tokio::io::AsyncReadExt;
    use tokio::time::{timeout, Duration};
    let case = Case::new();
    let cursor = case.folder.join("cursor");
    let first = case.begin();
    assert!(first.save(30).unwrap());
    fs::write(&cursor, "advanced").unwrap();
    let mut cmd = isolation::command("/bin/sh");
    cmd.args(["-c", "printf x; read -r line || :"])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .kill_on_drop(true);
    inherit(&mut cmd, first.lock());
    let mut child = cmd.spawn().unwrap();
    let mut output = child.stdout.take().unwrap();
    let mut ready = [0];
    let limit = Duration::from_secs(10);
    timeout(limit, output.read_exact(&mut ready))
        .await
        .unwrap()
        .unwrap();
    drop(first);
    assert!(case.open().unwrap().is_none());
    assert!(cursor.exists());
    drop(child.stdin.take());
    timeout(limit, child.wait()).await.unwrap().unwrap();
    drop(case.begin());
    assert!(!cursor.exists());
}

#[test]
fn a_failed_save_cannot_start_work_and_a_corrupt_record_never_applies() {
    let case = Case::new();
    let first = case.begin();
    let staging = first.path.with_extension("new");
    fs::create_dir(&staging).unwrap();
    assert!(first.save(30).is_err());
    assert!(!first.path.exists());
    fs::remove_dir(&staging).unwrap();
    assert!(first.save(30).unwrap());
    let record = first.path.clone();
    let cursor = case.folder.join("cursor");
    fs::write(&cursor, "keep").unwrap();
    fs::write(&record, "{").unwrap();
    drop(first);
    assert!(case.open().is_err());
    assert!(record.exists());
    assert_eq!(fs::read(cursor).unwrap(), b"keep");
}

#[test]
fn failed_restore_is_retried_only_in_the_original_directory_without_links() {
    let case = Case::new();
    let cursor = case.folder.join("cursor");
    fs::write(&cursor, "original").unwrap();
    let first = case.begin();
    assert!(first.save(30).unwrap());
    let record = first.path.clone();
    drop(first);
    let moved = case.top.join("saved");
    fs::rename(&case.folder, &moved).unwrap();
    fs::create_dir(&case.folder).unwrap();
    fs::write(&cursor, "different").unwrap();
    assert!(case.open().is_err() && record.exists());
    assert_eq!(fs::read(&cursor).unwrap(), b"different");
    fs::remove_dir_all(&case.folder).unwrap();
    fs::rename(&moved, &case.folder).unwrap();

    let untouched = case.top.join("untouched");
    fs::rename(&cursor, &untouched).unwrap();
    fs::write(&untouched, "preserved").unwrap();
    symlink(&untouched, &cursor).unwrap();
    assert!(case.open().is_err() && record.exists());
    fs::remove_file(&cursor).unwrap();
    drop(case.begin());
    assert_eq!(fs::read(&untouched).unwrap(), b"preserved");
    assert_eq!(fs::read(&cursor).unwrap(), b"original");
    assert!(!record.exists());
}

#[test]
fn nested_state_is_left_alone_and_cannot_be_replaced_by_a_saved_file() {
    let case = Case::new();
    let nested = case.folder.join("cache/nested");
    fs::create_dir_all(&nested).unwrap();
    fs::write(nested.join("data"), "initial").unwrap();
    let cursor = case.folder.join("cursor");
    fs::write(&cursor, "before").unwrap();
    let first = case.begin();
    assert!(first.save(30).unwrap());
    let record = first.path.clone();
    drop(first);

    fs::write(nested.join("data"), "updated").unwrap();
    fs::remove_file(&cursor).unwrap();
    fs::create_dir(&cursor).unwrap();
    fs::write(cursor.join("extra"), "keep").unwrap();
    assert!(case.open().is_err() && record.exists());
    assert_eq!(fs::read(cursor.join("extra")).unwrap(), b"keep");
    fs::rename(&cursor, case.folder.join("another")).unwrap();
    drop(case.begin());
    assert_eq!(fs::read(&cursor).unwrap(), b"before");
    assert_eq!(fs::read(nested.join("data")).unwrap(), b"updated");
    assert_eq!(fs::read(case.folder.join("another/extra")).unwrap(), b"keep");
    assert!(!record.exists());
}

#[test]
fn oversized_state_remains_usable_without_a_partial_snapshot() {
    let case = Case::new();
    let cursor = case.folder.join("cursor");
    File::create(&cursor)
        .unwrap()
        .set_len(STATE_CAP + 1)
        .unwrap();
    let journal = case.begin();
    assert!(!journal.save(30).unwrap());
    assert!(!journal.path.exists());
    drop(journal);
    drop(case.begin());
    assert_eq!(fs::metadata(cursor).unwrap().len(), STATE_CAP + 1);
}
