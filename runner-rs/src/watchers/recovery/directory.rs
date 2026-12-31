//! Only direct, ordinary files in a pinned watcher directory. Never write
//! through a name the program supplied, even when undoing an interrupted run.

use std::ffi::{CStr, CString};
use std::fs::File;
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, IntoRawFd};
use std::os::unix::fs::MetadataExt;
use std::path::Path;

use super::{invalid, Files, MAX_FILES, STATE_CAP};
use crate::isolation;

pub(super) fn name(bytes: &[u8]) -> io::Result<CString> {
    if bytes.is_empty() || bytes.len() > 255 || matches!(bytes, b"." | b"..") || bytes.contains(&b'/') {
        return Err(invalid());
    }
    CString::new(bytes).map_err(|_| invalid())
}

fn child(parent: &File, entry: &CStr, create: bool) -> io::Result<File> {
    let fd = parent.as_raw_fd();
    let mut made = false;
    if create {
        // SAFETY: the parent is pinned and entry names a single component.
        made = unsafe { libc::mkdirat(fd, entry.as_ptr(), 0o700) } == 0;
        if !made {
            let err = io::Error::last_os_error();
            if err.kind() != io::ErrorKind::AlreadyExists {
                return Err(err);
            }
        }
    }
    let dir = File::from(
        isolation::open_at(fd, entry, libc::O_DIRECTORY | libc::O_RDONLY)
            .ok_or_else(io::Error::last_os_error)?,
    );
    if made {
        isolation::chown_file(&dir)?;
        parent.sync_all()?;
    }
    Ok(dir)
}

pub(super) fn open(bot: &Path, watcher: &str, create: bool) -> io::Result<File> {
    let root = isolation::open_unfollowed(bot, libc::O_DIRECTORY)?;
    let state = child(&root, c".state", create)?;
    child(&state, &name(watcher.as_bytes())?, create)
}

struct Entries(*mut libc::DIR);

impl Drop for Entries {
    fn drop(&mut self) {
        // SAFETY: this stream has a single owner.
        unsafe { libc::closedir(self.0) };
    }
}

fn entries(dir: &File, limit: usize, saved: Option<&Files>) -> io::Result<Vec<CString>> {
    // A separate open description starts at the first entry every time.
    let fd = isolation::open_at(dir.as_raw_fd(), c".", libc::O_RDONLY | libc::O_DIRECTORY)
        .ok_or_else(io::Error::last_os_error)?
        .into_raw_fd();
    // SAFETY: fd refers to an open directory, owned by the stream on success.
    let stream = unsafe { libc::fdopendir(fd) };
    if stream.is_null() {
        let err = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(err);
    }
    let stream = Entries(stream);
    let mut found = Vec::new();
    loop {
        // SAFETY: clear this thread's errno to distinguish end of directory
        // from a failed read. Copy d_name before the next call on the stream.
        let entry = unsafe {
            #[cfg(target_os = "linux")]
            let errno = libc::__errno_location();
            #[cfg(target_os = "macos")]
            let errno = libc::__error();
            *errno = 0;
            let row = libc::readdir(stream.0);
            if row.is_null() {
                if *errno != 0 {
                    return Err(io::Error::last_os_error());
                }
                return Ok(found);
            }
            CStr::from_ptr((*row).d_name.as_ptr()).to_owned()
        };
        if matches!(entry.to_bytes(), b"." | b"..") {
            continue;
        }
        // The watcher owns any subdirectories. Leave them alone without
        // descending into them or mistaking a link for a directory.
        let mut info = std::mem::MaybeUninit::<libc::stat>::uninit();
        // SAFETY: the parent is pinned and fstatat initializes info on success.
        let kind = unsafe {
            if libc::fstatat(
                dir.as_raw_fd(),
                entry.as_ptr(),
                info.as_mut_ptr(),
                libc::AT_SYMLINK_NOFOLLOW,
            ) != 0
            {
                return Err(io::Error::last_os_error());
            }
            info.assume_init().st_mode & libc::S_IFMT
        };
        if kind == libc::S_IFDIR {
            if saved.is_some_and(|files| files.contains_key(&entry)) {
                return Err(invalid());
            }
            continue;
        }
        if kind != libc::S_IFREG {
            return Err(invalid());
        }
        found.push(entry);
        if found.len() > limit {
            return Ok(found);
        }
    }
}

fn regular(dir: &File, entry: &CStr) -> io::Result<File> {
    let file = File::from(
        isolation::open_at(dir.as_raw_fd(), entry, libc::O_RDONLY | libc::O_NONBLOCK)
            .ok_or_else(io::Error::last_os_error)?,
    );
    let info = file.metadata()?;
    if !info.is_file() || info.nlink() != 1 {
        return Err(invalid());
    }
    if isolation::identity().is_some_and(|(uid, _)| uid != info.uid()) {
        // Never hand a different user's file to the bot during recovery.
        return Err(invalid());
    }
    Ok(file)
}

pub(super) fn snapshot(dir: &File) -> io::Result<Option<Files>> {
    let names = entries(dir, MAX_FILES, None)?;
    if names.len() > MAX_FILES {
        return Ok(None);
    }
    let mut remaining = STATE_CAP;
    let mut files = Files::new();
    for entry in names {
        let file = regular(dir, &entry)?;
        let mut bytes = Vec::new();
        file.take(remaining + 1).read_to_end(&mut bytes)?;
        if bytes.len() as u64 > remaining {
            return Ok(None);
        }
        remaining -= bytes.len() as u64;
        files.insert(entry, bytes);
    }
    Ok(Some(files))
}

fn remove(dir: &File, entry: &CStr) -> io::Result<()> {
    // SAFETY: the pinned directory and single file name outlive unlinkat.
    if unsafe { libc::unlinkat(dir.as_raw_fd(), entry.as_ptr(), 0) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn replace(dir: &File, entry: &CStr, bytes: &[u8]) -> io::Result<()> {
    let temp = CString::new(format!(".restore-{}", uuid::Uuid::new_v4())).unwrap();
    let fd = dir.as_raw_fd();
    // SAFETY: create a fresh, private inode in the pinned directory.
    let raw = unsafe {
        libc::openat(
            fd,
            temp.as_ptr(),
            libc::O_CREAT | libc::O_EXCL | libc::O_CLOEXEC | libc::O_WRONLY | libc::O_NOFOLLOW,
            0o600 as libc::c_uint,
        )
    };
    if raw < 0 {
        return Err(io::Error::last_os_error());
    }
    use std::os::fd::FromRawFd;
    // SAFETY: raw is a new descriptor with no other owner.
    let mut out = unsafe { File::from_raw_fd(raw) };
    let result = (|| {
        out.write_all(bytes)?;
        isolation::chown_file(&out)?;
        out.sync_all()?;
        // SAFETY: rename replaces a single entry without following links.
        if unsafe { libc::renameat(fd, temp.as_ptr(), fd, entry.as_ptr()) } != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    })();
    if result.is_err() {
        let _ = remove(dir, &temp);
    }
    result
}

pub(super) fn restore(dir: &File, files: &Files) -> io::Result<()> {
    // Allow the program to add as many files as it started with, plus
    // the temporary file an interrupted replacement may have left behind.
    let limit = 2 * MAX_FILES + 1;
    let current = entries(dir, limit, Some(files))?;
    if current.len() > limit {
        return Err(invalid());
    }
    for entry in &current {
        regular(dir, entry)?;
    }
    for entry in &current {
        if !files.contains_key(entry) {
            remove(dir, entry)?;
        }
    }
    for (entry, bytes) in files {
        replace(dir, entry, bytes)?;
    }
    dir.sync_all()
}
