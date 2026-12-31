//! Keep the pre-run cursor until the hub accepts the report. A crash after
//! acceptance but before removal can repeat an event. Never assume acceptance.

mod directory;
#[cfg(test)]
mod tests;

use std::collections::BTreeMap;
use std::ffi::CString;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use base64::{engine::general_purpose::STANDARD as BASE64, Engine};
use serde::{Deserialize, Serialize};

use super::{MAX_TIMEOUT, STATE_CAP};
use crate::{isolation, regular_file};

const MAX_FILES: usize = 1024;
// Base64 of 1 MiB and up to 1024 names, plus the directory and metadata.
const RECORD_CAP: u64 = 2 * STATE_CAP;
type Files = BTreeMap<CString, Vec<u8>>;

fn invalid() -> io::Error {
    io::Error::other("unsafe or incomplete watcher state; recovery stopped")
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Record {
    version: u8,
    bot: String,
    name: String,
    path: String,
    dev: u64,
    ino: u64,
    timeout: i64,
    files: Vec<(String, String)>,
}

impl Record {
    fn decode(self) -> io::Result<Files> {
        if self.files.len() > MAX_FILES || !(1..=MAX_TIMEOUT).contains(&self.timeout) {
            return Err(invalid());
        }
        let mut remaining = STATE_CAP;
        let mut files = Files::new();
        for (entry, content) in self.files {
            let raw = BASE64.decode(entry).map_err(|_| invalid())?;
            let entry = directory::name(&raw)?;
            let content = BASE64.decode(content).map_err(|_| invalid())?;
            remaining = remaining
                .checked_sub(content.len() as u64)
                .ok_or_else(invalid)?;
            if files.insert(entry, content).is_some() {
                return Err(invalid());
            }
        }
        Ok(files)
    }
}

fn private(file: &File, mode: u32) -> io::Result<()> {
    let meta = file.metadata()?;
    // SAFETY: geteuid has no preconditions.
    if meta.uid() != unsafe { libc::geteuid() }
        || meta.mode() & 0o7777 != mode
        || (meta.is_file() && meta.nlink() != 1)
    {
        return Err(invalid());
    }
    Ok(())
}

pub(super) struct Journal<'a> {
    bot: &'a str,
    name: &'a str,
    root: &'a Path,
    path: PathBuf,
    folder: File,
    lock: File,
}

impl<'a> Journal<'a> {
    pub(super) fn open(
        state: &Path,
        bot: &'a str,
        name: &'a str,
        root: &'a Path,
    ) -> io::Result<Option<Self>> {
        let folder = state.join("watchers");
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&folder)?;
        if !fs::symlink_metadata(&folder)?.is_dir() {
            return Err(invalid());
        }
        let pinned = isolation::open_unfollowed(&folder, libc::O_DIRECTORY)?;
        private(&pinned, 0o700)?;
        let key = crate::gitrun::sha256_hex(format!("{bot}\0{name}").as_bytes());
        let path = folder.join(key);
        let marker = path.with_extension("lock");
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&marker)
        {
            Ok(_) => {
                pinned.sync_all()?;
                isolation::open_unfollowed(state, libc::O_DIRECTORY)?.sync_all()?;
            }
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(e),
        }
        // The only inherited descriptor is read-only and contains no user data.
        // Never explicitly unlock: a child may still hold the same description.
        let lock = regular_file::open(&marker, OpenOptions::new().read(true), 0)?;
        private(&lock, 0o600)?;
        match lock.try_lock() {
            Ok(()) => {}
            Err(fs::TryLockError::WouldBlock) => return Ok(None),
            Err(fs::TryLockError::Error(e)) => return Err(e),
        }
        let journal = Self {
            bot,
            name,
            root,
            path,
            folder: pinned,
            lock,
        };
        journal.recover()?;
        Ok(Some(journal))
    }

    fn state(&self) -> PathBuf {
        self.root.join(".state").join(self.name)
    }

    pub(super) fn lock(&self) -> &File {
        &self.lock
    }

    /// False only for a state larger than the historical snapshot limit.
    pub(super) fn save(&self, timeout: i64) -> io::Result<bool> {
        let state = self.state();
        crate::repo_safety::outside_installation(&state).map_err(io::Error::other)?;
        let dir = directory::open(self.root, self.name, true)?;
        let info = dir.metadata()?;
        let Some(files) = directory::snapshot(&dir)? else {
            return Ok(false);
        };
        let record = Record {
            version: 1,
            bot: self.bot.into(),
            name: self.name.into(),
            path: BASE64.encode(state.as_os_str().as_bytes()),
            dev: info.dev(),
            ino: info.ino(),
            timeout,
            files: files
                .into_iter()
                .map(|(entry, data)| (BASE64.encode(entry.to_bytes()), BASE64.encode(data)))
                .collect(),
        };
        let data = serde_json::to_vec(&record).map_err(|_| invalid())?;
        if data.len() as u64 > RECORD_CAP {
            return Err(invalid());
        }
        let staged = self.path.with_extension("new");
        // Only an interrupted save can leave a staging file under this lock.
        match fs::remove_file(&staged) {
            Ok(()) => {}
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e),
        }
        let mut output = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&staged)?;
        output.write_all(&data)?;
        output.sync_all()?;
        fs::rename(staged, &self.path)?;
        self.folder.sync_all()?;
        Ok(true)
    }

    fn recover(&self) -> io::Result<()> {
        let file = match regular_file::open(&self.path, OpenOptions::new().read(true), RECORD_CAP) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
            Err(e) => return Err(e),
        };
        private(&file, 0o600)?;
        let mut bytes = Vec::new();
        file.take(RECORD_CAP + 1).read_to_end(&mut bytes)?;
        if bytes.len() as u64 > RECORD_CAP {
            return Err(invalid());
        }
        let record: Record = serde_json::from_slice(&bytes).map_err(|_| invalid())?;
        crate::repo_safety::outside_installation(&self.state()).map_err(io::Error::other)?;
        let dir = directory::open(self.root, self.name, false)?;
        let info = dir.metadata()?;
        if record.version != 1
            || record.bot != self.bot
            || record.name != self.name
            || record.path != BASE64.encode(self.state().as_os_str().as_bytes())
            || record.dev != info.dev()
            || record.ino != info.ino()
        {
            return Err(invalid());
        }
        let files = record.decode()?;
        directory::restore(&dir, &files)?;
        self.clear()
    }

    pub(super) fn clear(&self) -> io::Result<()> {
        fs::remove_file(&self.path)?;
        self.folder.sync_all()
    }
}

/// Only the child changes its copy of the descriptor flags. A concurrent
/// runner start or an orphan holding the file keeps recovery out of its way.
pub(super) fn inherit(cmd: &mut tokio::process::Command, lock: &File) {
    let fd = lock.as_raw_fd();
    // SAFETY: the caller keeps lock open through spawn. Only fcntl runs in
    // the child between fork and exec. Other descriptors stay close-on-exec.
    unsafe {
        cmd.pre_exec(move || {
            if libc::fcntl(fd, libc::F_SETFD, 0) < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
}
