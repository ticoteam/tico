//! Docker Gateway identities. A slot is returned only after its processes and files are cleaned.
//! The supervisor owns the pool and private parent; bot code cannot allocate or replace either.
use std::collections::BTreeSet;
use std::ffi::CStr;
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};

use crate::env::Env;
use crate::isolation::{open_at, pinned_parent};

pub const POOL_ENV: &str = "TICO_RUNNER_TURN_UIDS";
/// Every slot is leased or quarantined: the turn waits for one instead of failing (execute.rs take_turn_user).
pub const BUSY: &str = "All Docker turn users are busy";
const FIRST: u32 = 10100;
const LAST: u32 = 10163;
const PRIVATE: &str = "/run/tico-runner/turns";
const WALK_LIMIT: usize = 5_000_000;

fn parse(value: &str) -> Result<Vec<u32>, String> {
    let (a, b) = value
        .split_once('-')
        .ok_or("turn-user pool must be a UID range")?;
    let a: u32 = a.parse().map_err(|_| "invalid turn-user pool")?;
    let b: u32 = b.parse().map_err(|_| "invalid turn-user pool")?;
    if a < FIRST || b > LAST || a > b {
        return Err("turn-user pool is outside the reserved UID range".into());
    }
    Ok((a..=b).collect())
}

struct Pool {
    available: Mutex<BTreeSet<u32>>,
    #[cfg(all(test, target_os = "linux"))]
    before_clean: Mutex<Option<Box<dyn FnOnce() + Send>>>,
    gid: u32,
    bot: u32,
    home: PathBuf,
}

static POOL: OnceLock<Result<Option<Arc<Pool>>, String>> = OnceLock::new();

fn pool() -> Result<Option<Arc<Pool>>, String> {
    POOL.get_or_init(|| {
        let Some((bot, gid)) = crate::isolation::identity() else {
            return Ok(None);
        };
        let Some(value) = std::env::var(POOL_ENV).ok().filter(|v| !v.is_empty()) else {
            return Ok(None);
        };
        if !cfg!(target_os = "linux") {
            return Err("turn-user pool needs Linux".into());
        }
        let ids = parse(&value)?;
        let home = PathBuf::from(std::env::var("HOME").map_err(|_| "turn-user pool needs HOME")?);
        if !home.is_absolute() || home == Path::new("/") {
            return Err("invalid turn-user cleanup home".into());
        }
        std::fs::DirBuilder::new()
            .mode(0o711)
            .create(PRIVATE)
            .or_else(|e| {
                if e.kind() == std::io::ErrorKind::AlreadyExists {
                    Ok(())
                } else {
                    Err(e)
                }
            })
            .map_err(|e| e.to_string())?;
        crate::isolation::keep_supervisor_directory(Path::new(PRIVATE), 0o711)
            .map_err(|e| e.to_string())?;
        let pool = Arc::new(Pool {
            available: Mutex::new(BTreeSet::new()),
            #[cfg(all(test, target_os = "linux"))]
            before_clean: Mutex::default(),
            gid,
            bot,
            home,
        });
        // Crash recovery happens before any slot can be borrowed. Failed slots stay quarantined.
        for uid in ids {
            match pool.clean(uid) {
                Ok(()) => {
                    pool.available.lock().unwrap().insert(uid);
                }
                Err(e) => {
                    crate::util::log(&format!("Tico runner: turn user {uid} quarantined: {e}"))
                }
            }
        }
        Ok(Some(pool))
    })
    .clone()
}

pub fn initialize() -> Result<(), String> {
    pool().map(|_| ())
}

/// Kill any lingering processes owned by the shared `TICO_RUNNER_BOT_UID` (e.g. escaped `chrome-headless`,
/// `next-server`, or `ng build` daemons on Docker runners when 0 turns are running). Never touches the supervisor UID.
#[cfg(target_os = "linux")]
pub(crate) fn stop_bot_processes() -> Result<usize, String> {
    let Some((bot_uid, gid)) = crate::isolation::identity() else {
        return Ok(0);
    };
    let found = processes(bot_uid)?.len();
    if found == 0 {
        return Ok(0);
    }
    stop_processes(bot_uid, gid)?;
    Ok(found)
}

#[cfg(not(target_os = "linux"))]
pub(crate) fn stop_bot_processes() -> Result<usize, String> {
    Ok(0)
}

/// Whether this runner lends turn users (the Docker image's pool, once initialize has run). Without one, a harness that could run as
/// its own user (`isolated_user`) runs as `bot`, as before; only a Gateway turn needs a lease and fails without it.
pub fn available() -> bool {
    matches!(POOL.get(), Some(Ok(Some(_))))
} // never starts the pool's sweep: initialize does

/// Existing workspace files may be owner-only. Widen only bot-owned ordinary workspace inodes,
/// as their existing owner, so a leased user has the same file access through the shared group.
pub async fn share_workspace(paths: Vec<PathBuf>) -> Result<(), String> {
    tokio::task::spawn_blocking(move || share_workspace_blocking(&paths))
        .await
        .map_err(|e| e.to_string())?
}

/// Each root once, by its exact spelling: a chat's checkout is both its main and its execution path. Spellings that
/// only compare equal as paths (`checkout` and `checkout/.`) are both kept: through a symlink the walk takes only one.
fn distinct_roots(paths: &[PathBuf]) -> Vec<&PathBuf> {
    let mut seen = std::collections::HashSet::new();
    paths
        .iter()
        .filter(|p| seen.insert(p.as_os_str()))
        .collect()
}

pub(crate) fn share_workspace_blocking(paths: &[PathBuf]) -> Result<(), String> {
    let roots = distinct_roots(paths);
    let status = crate::isolation::std_command(crate::env::python()).args(["-c", r#"import errno,os,stat,sys
def wanted(m): return stat.S_IMODE(m)|0o060|(0o010 if m&0o111 else 0)
def share(name,dir_fd=None):
 # Open relative to the pinned directory without following a link, then decide on the opened inode.
 try: fd=os.open(name,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW,dir_fd=dir_fd)
 except OSError as e:
  # Gone, a link, or an inode this user may not read (the supervisor's own 0600 git-lock sidecar): not ours to widen.
  if e.errno in (errno.ENOENT,errno.ELOOP,errno.EACCES,errno.EPERM): return
  raise
 try:
  s=os.fstat(fd)
  if s.st_uid==os.geteuid() and (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode) and s.st_nlink==1) and wanted(s.st_mode)!=stat.S_IMODE(s.st_mode):
   os.fchmod(fd,wanted(s.st_mode))
 finally: os.close(fd)
for root in sys.argv[1:]:
 share(root)
 for base,dirs,files,fd in os.fwalk(root,follow_symlinks=False):
  for name in dirs+files:
   # Git beside the walk (another lane, a background fetch) removes its lock and temporary files: gone is fine.
   try: s=os.stat(name,dir_fd=fd,follow_symlinks=False)
   except FileNotFoundError: continue
   # Already shared: nothing to open or change. Anything else is decided again on the opened inode.
   if s.st_uid==os.geteuid() and (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode) and s.st_nlink==1) and wanted(s.st_mode)!=stat.S_IMODE(s.st_mode): share(name,fd)
"#]).args(roots).env_clear().status().map_err(|e| e.to_string())?;
    if status.success() {
        Ok(())
    } else {
        Err("cannot share the bot workspace with its turn user".into())
    }
}

/// The relay and the harness retain this lease until the attempt's cleanup has finished.
pub struct Lease {
    pool: Arc<Pool>,
    pub uid: u32,
    pub dir: PathBuf,
    reuse: Reuse,
    /// The turn's own credential socket at a fixed path in `dir`, closed first when the lease ends.
    socket: Option<crate::gitcred::TurnSocket>,
}

enum Reuse {
    Quarantine,
    Allowed,
    WhileWaiting(std::sync::Weak<()>),
}

impl Lease {
    pub fn take() -> Result<Self, String> {
        let pool =
            pool()?.ok_or("Tico models need the current Docker runner image (not_isolated)")?;
        let uid = pool.available.lock().unwrap().pop_first().ok_or(BUSY)?;
        let dir = Path::new(PRIVATE).join(uid.to_string());
        let made = (|| {
            std::fs::DirBuilder::new().mode(0o700).create(&dir)?;
            std::os::unix::fs::lchown(&dir, Some(uid), Some(pool.gid))
        })();
        if let Err(e) = made {
            // Fail closed: the next runner start sweeps this slot before making it available again.
            return Err(format!("cannot prepare turn user {uid}: {e}"));
        }
        Ok(Self {
            pool,
            uid,
            dir,
            reuse: Reuse::Quarantine,
            socket: None,
        })
    }

    pub fn identity(&self) -> (u32, u32) {
        (self.uid, self.pool.gid)
    }

    /// The lease keeps the turn's credential socket, so the socket cannot outlive it: a later borrower of this UID
    /// binds the same path, and a socket dropped after the UID's return would race that turn's.
    pub fn hold_socket(&mut self, socket: crate::gitcred::TurnSocket) {
        self.socket = Some(socket);
    }

    pub fn socket(&self) -> Option<&crate::gitcred::TurnSocket> {
        self.socket.as_ref()
    }

    /// The turn's own HOME, in its private directory and removed with it. The shared HOME is every bot's to write,
    /// and what reads it (Python's user site and `.pth` files, ssh, shells, npm and pip config) would run a sibling's
    /// code as this user, Gateway key and all. pi needs nothing from there: its agent directory is the turn's own.
    pub fn private_home(&self, env: &mut Env) -> Result<(), String> {
        let home = self.dir.join("home");
        match std::fs::DirBuilder::new().mode(0o700).create(&home) {
            Ok(()) => std::os::unix::fs::lchown(&home, Some(self.uid), Some(self.pool.gid))
                .map_err(|e| e.to_string())?,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {} // a fallback hop on the same lease
            Err(e) => return Err(format!("cannot make the turn user's home: {e}")),
        }
        let info = std::fs::symlink_metadata(&home).map_err(|e| e.to_string())?;
        if !info.is_dir() || info.uid() != self.uid {
            return Err("invalid private turn home".into());
        }
        for (name, under) in [
            ("HOME", ""),
            ("XDG_CONFIG_HOME", ".config"),
            ("XDG_CACHE_HOME", ".cache"),
            ("XDG_DATA_HOME", ".local/share"),
            ("XDG_STATE_HOME", ".local/state"),
        ] {
            env.insert(
                name.into(),
                home.join(under)
                    .display()
                    .to_string()
                    .trim_end_matches('/')
                    .to_string(),
            );
        }
        env.insert("PYTHONNOUSERSITE".into(), "1".into());
        Ok(())
    }

    /// Called only after the relay listener and all in-flight model calls have actually stopped.
    pub fn permit_reuse(&mut self) {
        self.reuse = Reuse::Allowed;
    }

    /// A blocking sweep can outlive the turn awaiting it. Cancellation drops the turn's
    /// permit immediately, so the sweep still runs but cannot return the UID.
    pub(crate) fn permit_while_waiting(&mut self) -> Arc<()> {
        let permit = Arc::new(());
        self.reuse = Reuse::WhileWaiting(Arc::downgrade(&permit));
        permit
    }

    fn reusable(&self) -> bool {
        match &self.reuse {
            Reuse::Quarantine => false,
            Reuse::Allowed => true,
            Reuse::WhileWaiting(permit) => !std::thread::panicking() && permit.upgrade().is_some(),
        }
    }

    /// The credential socket and checkout grants must not stay live while a sweep is queued.
    pub(crate) fn revoke(&mut self) {
        self.socket.take();
        crate::checkout_groups::revoke(self.uid);
    }

    /// Only the Gateway hop gets the relay environment and private files. Subscription hosts stay unchanged.
    pub fn move_files(
        &self,
        env: &mut Env,
        files: &mut Vec<PathBuf>,
        id: (u32, u32),
        directory: &Path,
    ) -> Result<(), String> {
        use std::io::{Read, Write};
        use std::os::unix::fs::OpenOptionsExt;
        for file in files {
            if file.parent() == Some(directory) {
                continue;
            }
            let destination =
                directory.join(format!("credential-{}", uuid::Uuid::new_v4().simple()));
            let (parent, name) = pinned_parent(file).ok_or("invalid credential path")?;
            let fd = open_at(parent.as_raw_fd(), &name, libc::O_RDONLY | libc::O_NONBLOCK)
                .ok_or("cannot open turn credential")?;
            let input = std::fs::File::from(fd);
            let info = input.metadata().map_err(|e| e.to_string())?;
            if !info.is_file()
                || info.nlink() != 1
                || ![self.uid, self.pool.bot].contains(&info.uid())
            {
                return Err("turn credential is not an owned plain file".into());
            }
            let mut body = Vec::new();
            input
                .take(16 * 1024 * 1024 + 1)
                .read_to_end(&mut body)
                .map_err(|e| e.to_string())?;
            if body.len() > 16 * 1024 * 1024 {
                return Err("turn credential file is too large".into());
            }
            let mut out = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .custom_flags(libc::O_NOFOLLOW)
                .open(&destination)
                .map_err(|e| e.to_string())?;
            out.write_all(&body).map_err(|e| e.to_string())?;
            if unsafe { libc::fchown(out.as_raw_fd(), id.0, id.1) } != 0 {
                return Err(std::io::Error::last_os_error().to_string());
            }
            let old = file.display().to_string();
            for value in env.values_mut() {
                if value == &old {
                    *value = destination.display().to_string();
                }
            }
            std::fs::remove_file(&*file).map_err(|e| e.to_string())?;
            *file = destination;
        }
        Ok(())
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        self.revoke();
        match self.pool.clean(self.uid) {
            Ok(()) if self.reusable() => {
                self.pool.available.lock().unwrap().insert(self.uid);
            }
            Ok(()) => crate::util::log(&format!(
                "Tico runner: turn user {} quarantined after interrupted cleanup",
                self.uid
            )),
            Err(e) => crate::util::log(&format!(
                "Tico runner: turn user {} quarantined after cleanup: {e}",
                self.uid
            )),
        }
    }
}

impl Pool {
    fn clean(&self, uid: u32) -> Result<(), String> {
        #[cfg(all(test, target_os = "linux"))]
        if let Some(hook) = self.before_clean.lock().unwrap().take() {
            hook();
        }
        stop_processes(uid, self.gid)?;
        let private = Path::new(PRIVATE).join(uid.to_string());
        // A lease creates this supervisor-parented marker before doing anything as its UID, and removes
        // it only after all sweeps succeed. Unused clean slots need no repeated whole-home traversal.
        match std::fs::symlink_metadata(&private) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(e) => return Err(e.to_string()),
            Ok(info) if !info.is_dir() => return Err("invalid private turn directory".into()),
            Ok(_) => {}
        }
        // Restore owner-only workspace files to bot for the next turn. Sweep the whole shared home too:
        // leaving an inode owned by this UID there would give its next borrower owner rights.
        sweep(&self.home, uid, Some((self.bot, self.gid)))?;
        let relationship_root =
            crate::isolation::turn_dir().join(crate::sessions::RELATIONSHIP_RUNS);
        sweep_relationship_user(&relationship_root, uid).map_err(|e| e.to_string())?;
        for path in [
            PathBuf::from("/tmp"),
            PathBuf::from("/var/tmp"),
            PathBuf::from("/dev/shm"),
            private.clone(),
        ] {
            sweep(&path, uid, None)?;
        }
        // A crash between mkdir and chown can leave an empty supervisor-owned marker.
        if private.exists() {
            std::fs::remove_dir(&private).map_err(|e| e.to_string())?;
        }
        Ok(())
    }
}

fn sweep_relationship_user(root: &Path, uid: u32) -> std::io::Result<()> {
    let entries = match std::fs::read_dir(root) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e),
    };
    for entry in entries {
        let path = entry?.path();
        // Inspect only the children of the supervisor-owned root. Other UIDs may still be writing in theirs.
        match std::fs::symlink_metadata(&path) {
            Ok(info) if info.is_dir() && info.uid() == uid => std::fs::remove_dir_all(path)?,
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => return Err(e),
            _ => {}
        }
    }
    Ok(())
}

fn processes(uid: u32) -> Result<Vec<i32>, String> {
    let mut result = vec![];
    for entry in std::fs::read_dir("/proc").map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        let Ok(pid) = entry.file_name().to_string_lossy().parse::<i32>() else {
            continue;
        };
        let meta = match entry.metadata() {
            Ok(info) => info,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            Err(e) => return Err(e.to_string()),
        };
        if meta.uid() != uid {
            continue;
        }
        // Zombies cannot execute or retain open descriptors; their parent still needs to reap them.
        let stat = std::fs::read_to_string(entry.path().join("stat")).unwrap_or_default();
        if stat
            .rsplit_once(") ")
            .is_some_and(|(_, tail)| tail.starts_with('Z'))
        {
            continue;
        }
        result.push(pid);
    }
    Ok(result)
}

fn stop_processes(uid: u32, gid: u32) -> Result<(), String> {
    for _ in 0..10 {
        if processes(uid)?.is_empty() {
            return Ok(());
        }
        // kill(-1) as the slot user reaches only its own processes, detached descendants included, in one call a
        // forking process cannot outrun. Linux spares the caller (and setpriv execs kill, leaving no wrapper), but
        // the helper dying of SIGKILL would not be a failure either: /proc, checked again above, decides.
        use std::os::unix::process::ExitStatusExt;
        let status = crate::isolation::std_command_as(Some((uid, gid)), "/bin/kill")
            .args(["-KILL", "--", "-1"])
            .env_clear()
            .status()
            .map_err(|e| e.to_string())?;
        if !status.success() && status.signal() != Some(libc::SIGKILL) {
            return Err(format!("cannot kill turn-user processes: {status}"));
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    Err("turn-user processes are still alive".into())
}

/// Pinned, no-follow traversal. Only the slot's inodes change ownership or are removed. A bounded walk
/// or any IO error quarantines the slot instead of returning it with unknown leftovers.
fn sweep(path: &Path, uid: u32, destination: Option<(u32, u32)>) -> Result<(), String> {
    let Some((parent, name)) = pinned_parent(path) else {
        return Err("invalid cleanup root".into());
    };
    let mut budget = WALK_LIMIT;
    walk(parent.as_raw_fd(), &name, uid, destination, &mut budget).map_err(|e| e.to_string())
}

/// An entry that is gone needs no cleanup: a concurrent git, cargo or disk cleanup removed it. Any other error stands.
fn unless_gone(e: std::io::Error) -> std::io::Result<()> {
    if e.kind() == std::io::ErrorKind::NotFound {
        Ok(())
    } else {
        Err(e)
    }
}

/// The result of unlinking the entry pinned by `fd`. A name someone else removed first is fine only when the inode
/// has no name left: one that was renamed instead is a leftover, and the slot is quarantined.
fn unlinked(fd: &OwnedFd, status: i32) -> std::io::Result<()> {
    if status == 0 {
        return Ok(());
    }
    let e = std::io::Error::last_os_error();
    let mut raw = std::mem::MaybeUninit::<libc::stat>::uninit();
    if e.kind() == std::io::ErrorKind::NotFound
        && unsafe { libc::fstat(fd.as_raw_fd(), raw.as_mut_ptr()) } == 0
        && unsafe { raw.assume_init() }.st_nlink == 0
    {
        return Ok(());
    }
    Err(e)
}

fn walk(
    parent: i32,
    name: &CStr,
    uid: u32,
    destination: Option<(u32, u32)>,
    budget: &mut usize,
) -> std::io::Result<()> {
    if *budget == 0 {
        return Err(std::io::Error::other(
            "turn cleanup traversal limit reached",
        ));
    }
    *budget -= 1;
    let mut raw = std::mem::MaybeUninit::<libc::stat>::uninit();
    // A directory replaced by a file or link before it is opened is classified once more, and what took its place is
    // cleaned as what it is. A second replacement is no accident of timing: the slot is quarantined.
    let mut replaced = false;
    let (info, directory) = loop {
        #[cfg(test)]
        beside::reached("classify", name);
        if unsafe {
            libc::fstatat(
                parent,
                name.as_ptr(),
                raw.as_mut_ptr(),
                libc::AT_SYMLINK_NOFOLLOW,
            )
        } != 0
        {
            return unless_gone(std::io::Error::last_os_error());
        }
        let info = unsafe { raw.assume_init() };
        if info.st_mode & libc::S_IFMT != libc::S_IFDIR {
            break (info, None);
        }
        #[cfg(test)]
        beside::reached("open", name);
        if let Some(fd) = open_at(parent, name, libc::O_RDONLY | libc::O_DIRECTORY) {
            break (info, Some(fd));
        }
        let e = std::io::Error::last_os_error();
        if replaced || !matches!(e.raw_os_error(), Some(libc::ENOTDIR | libc::ELOOP)) {
            return unless_gone(e);
        }
        replaced = true;
    };
    if let Some(fd) = directory {
        let duplicate = unsafe { libc::fcntl(fd.as_raw_fd(), libc::F_DUPFD_CLOEXEC, 0) };
        if duplicate < 0 {
            return Err(std::io::Error::last_os_error());
        }
        let stream = unsafe { libc::fdopendir(duplicate) };
        if stream.is_null() {
            unsafe {
                libc::close(duplicate);
            }
            return Err(std::io::Error::last_os_error());
        }
        struct Directory(*mut libc::DIR);
        impl Drop for Directory {
            fn drop(&mut self) {
                unsafe {
                    libc::closedir(self.0);
                }
            }
        }
        let stream = Directory(stream);
        loop {
            #[cfg(target_os = "linux")]
            unsafe {
                *libc::__errno_location() = 0;
            }
            let entry = unsafe { libc::readdir(stream.0) };
            if entry.is_null() {
                #[cfg(target_os = "linux")]
                if unsafe { *libc::__errno_location() } != 0 {
                    return Err(std::io::Error::last_os_error());
                }
                break;
            }
            let child = unsafe { CStr::from_ptr((*entry).d_name.as_ptr()) }.to_owned();
            if matches!(child.to_bytes(), b"." | b"..") {
                continue;
            }
            walk(fd.as_raw_fd(), &child, uid, destination, budget)?;
        }
        // Reclassify the opened inode, not a potentially replaced directory entry.
        if unsafe { libc::fstat(fd.as_raw_fd(), raw.as_mut_ptr()) } != 0 {
            return Err(std::io::Error::last_os_error());
        }
        if unsafe { raw.assume_init() }.st_uid == uid {
            let (owner, group) =
                destination.unwrap_or_else(|| unsafe { (libc::geteuid(), libc::getegid()) });
            if unsafe { libc::fchown(fd.as_raw_fd(), owner, group) } != 0 {
                return Err(std::io::Error::last_os_error());
            }
            if destination.is_none() {
                #[cfg(test)]
                beside::reached("remove", name);
                unlinked(&fd, unsafe {
                    libc::unlinkat(parent, name.as_ptr(), libc::AT_REMOVEDIR)
                })?;
            }
        }
    } else if info.st_uid == uid {
        // O_PATH pins symlinks and special files without opening their targets (Linux only).
        #[cfg(target_os = "linux")]
        {
            #[cfg(test)]
            beside::reached("open", name);
            let Some(fd) = open_at(parent, name, libc::O_PATH) else {
                return unless_gone(std::io::Error::last_os_error());
            };
            if unsafe { libc::fstat(fd.as_raw_fd(), raw.as_mut_ptr()) } != 0 {
                return Err(std::io::Error::last_os_error());
            }
            let pinned = unsafe { raw.assume_init() };
            if pinned.st_uid != uid {
                return Ok(());
            }
            if pinned.st_mode & libc::S_IFMT == libc::S_IFDIR {
                return Err(std::io::Error::other("cleanup entry changed type"));
            }
            let (owner, group) =
                destination.unwrap_or_else(|| unsafe { (libc::geteuid(), libc::getegid()) });
            let empty = std::ffi::CString::new("").unwrap();
            if unsafe {
                libc::fchownat(
                    fd.as_raw_fd(),
                    empty.as_ptr(),
                    owner,
                    group,
                    libc::AT_EMPTY_PATH | libc::AT_SYMLINK_NOFOLLOW,
                )
            } != 0
            {
                return Err(std::io::Error::last_os_error());
            }
            if destination.is_none() {
                // Another name for this inode may survive the unlink. Now supervisor-owned, it is stripped of every
                // permission (the turn's umask left it group-readable) so no sibling can read it through that name.
                if pinned.st_mode & libc::S_IFMT != libc::S_IFLNK {
                    let path = std::ffi::CString::new(format!("/proc/self/fd/{}", fd.as_raw_fd()))
                        .unwrap();
                    if unsafe { libc::chmod(path.as_ptr(), 0) } != 0 {
                        return Err(std::io::Error::last_os_error());
                    }
                }
                #[cfg(test)]
                beside::reached("remove", name);
                unlinked(&fd, unsafe { libc::unlinkat(parent, name.as_ptr(), 0) })?;
                // Those other names are leftovers this sweep may never reach: quarantine instead of reusing the UID.
                if pinned.st_nlink > 1 {
                    return Err(std::io::Error::other("turn-owned file has another name"));
                }
            }
        }
    }
    Ok(())
}

/// Changes a test makes to the tree between two steps of `walk`, as a concurrent git, cargo or cleaner would.
#[cfg(test)]
pub(crate) mod beside {
    use std::cell::RefCell;
    use std::ffi::CStr;

    type Change = Box<dyn FnMut(&str)>;
    thread_local! {
        static CHANGE: RefCell<Option<(String, Change)>> = const { RefCell::new(None) };
    }

    /// Call `change` with each step (`classify`, `open`, `remove`) this thread's walks reach for the entry `name`.
    #[cfg(target_os = "linux")]
    pub(crate) fn on(name: &str, change: impl FnMut(&str) + 'static) {
        CHANGE.set(Some((name.into(), Box::new(change))));
    }

    pub(super) fn reached(step: &str, name: &CStr) {
        CHANGE.with_borrow_mut(|c| {
            if let Some((_, change)) = c.as_mut().filter(|(n, _)| n.as_bytes() == name.to_bytes()) {
                change(step);
            }
        });
    }
}

/// A pool of one slot no turn uses, outside the runner's own pool.
#[cfg(all(test, target_os = "linux"))]
pub(crate) struct TestPool(Arc<Pool>);

#[cfg(all(test, target_os = "linux"))]
impl TestPool {
    pub(crate) fn new() -> Self {
        let (bot, gid) = unsafe { (libc::geteuid(), libc::getegid()) };
        Self(Arc::new(Pool {
            available: Mutex::new(BTreeSet::new()),
            before_clean: Mutex::default(),
            gid,
            bot,
            home: "/nonexistent".into(),
        }))
    }

    /// The slot, lent out. It has no private directory, so its cleanup sweeps nothing.
    pub(crate) fn lease(&self) -> Lease {
        Lease {
            pool: self.0.clone(),
            uid: LAST,
            dir: Path::new(PRIVATE).join(LAST.to_string()),
            reuse: Reuse::Quarantine,
            socket: None,
        }
    }

    pub(crate) fn returned(&self) -> bool {
        self.0.available.lock().unwrap().contains(&LAST)
    }

    pub(crate) fn before_clean(&self, hook: impl FnOnce() + Send + 'static) {
        *self.0.before_clean.lock().unwrap() = Some(Box::new(hook));
    }

    pub(crate) async fn wait_for_cleanup(&self) {
        // The lease holds the only other pool reference until its destructor has finished.
        tokio::time::timeout(std::time::Duration::from_secs(5), async {
            while Arc::strong_count(&self.0) > 1 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("the lease did not finish cleanup");
    }

    /// Hold up every return to the pool until the sender is used, for five seconds at most. The thread answers
    /// whether it was used in time.
    pub(crate) fn hold_returns(
        &self,
    ) -> (std::sync::mpsc::Sender<()>, std::thread::JoinHandle<bool>) {
        let (go, wait) = std::sync::mpsc::channel();
        let (held, holding) = std::sync::mpsc::channel();
        let pool = self.0.clone();
        let holder = std::thread::spawn(move || {
            let _available = pool.available.lock().unwrap();
            held.send(()).unwrap();
            wait.recv_timeout(std::time::Duration::from_secs(5)).is_ok()
        });
        holding.recv().unwrap();
        (go, holder)
    }
}

#[cfg(all(test, target_os = "linux"))]
mod sweep_tests {
    use super::*;

    /// A tree this user owns, swept as if the user were a turn's. `entry` in it is what the tests change mid-sweep.
    struct Swept {
        base: PathBuf,
        root: PathBuf,
        entry: PathBuf,
    }

    impl Swept {
        fn new(directory: bool) -> Self {
            let base =
                std::env::temp_dir().join(format!("tico-sweep-{}", uuid::Uuid::new_v4().simple()));
            let root = base.join("root");
            let entry = root.join("entry");
            std::fs::create_dir_all(&root).unwrap();
            std::fs::write(root.join("kept"), "x").unwrap();
            if directory {
                std::fs::create_dir(&entry).unwrap();
            } else {
                std::fs::write(&entry, "x").unwrap();
            }
            Self { base, root, entry }
        }

        fn remove(&self) -> Result<(), String> {
            sweep(&self.root, unsafe { libc::geteuid() }, None)
        }
    }

    impl Drop for Swept {
        fn drop(&mut self) {
            beside::on("", |_| {});
            let _ = std::fs::remove_dir_all(&self.base);
        }
    }

    fn take_away(path: &Path) {
        if path.symlink_metadata().unwrap().is_dir() {
            std::fs::remove_dir(path).unwrap();
        } else {
            std::fs::remove_file(path).unwrap();
        }
    }

    #[test]
    fn an_entry_removed_beside_the_sweep_does_not_fail_it() {
        for directory in [true, false] {
            for step in ["open", "remove"] {
                let tree = Swept::new(directory);
                let entry = tree.entry.clone();
                beside::on("entry", move |at| {
                    if at == step {
                        take_away(&entry);
                    }
                });
                assert_eq!(tree.remove(), Ok(()), "directory {directory}, {step}");
                assert!(!tree.root.exists(), "the rest of the tree is still swept");
            }
        }
    }

    #[test]
    fn a_directory_replaced_beside_the_sweep_is_cleaned_as_what_replaced_it() {
        for link in [true, false] {
            let tree = Swept::new(true);
            let outside = tree.base.join("outside");
            std::fs::create_dir(&outside).unwrap();
            std::fs::write(outside.join("file"), "x").unwrap();
            let (entry, target) = (tree.entry.clone(), outside.clone());
            let mut replaced = false;
            beside::on("entry", move |at| {
                if at == "open" && !replaced {
                    replaced = true;
                    take_away(&entry);
                    if link {
                        std::os::unix::fs::symlink(&target, &entry).unwrap();
                    } else {
                        std::fs::write(&entry, "x").unwrap();
                    }
                }
            });
            assert_eq!(tree.remove(), Ok(()), "link {link}");
            assert!(!tree.root.exists(), "the replacement is swept too");
            assert!(outside.join("file").exists(), "a link is never followed");
        }
    }

    #[test]
    fn a_directory_replaced_again_and_again_fails_the_sweep() {
        let tree = Swept::new(true);
        let entry = tree.entry.clone();
        let opens = std::rc::Rc::new(std::cell::Cell::new(0));
        let seen = opens.clone();
        beside::on("entry", move |at| {
            take_away(&entry);
            if at == "classify" {
                std::fs::create_dir(&entry).unwrap();
            } else {
                seen.set(seen.get() + 1);
                std::fs::write(&entry, "x").unwrap();
            }
        });
        let e = tree.remove().unwrap_err();
        assert!(e.contains("os error 20"), "ENOTDIR: {e}");
        assert_eq!(opens.get(), 2, "one more try, then quarantine");
    }

    /// Each of these leaves something of the turn's behind, or may have: the slot must not be lent again.
    #[test]
    fn what_a_sweep_cannot_finish_still_fails_it() {
        // Renamed away instead of removed: the name is gone, the inode is not.
        for directory in [true, false] {
            let tree = Swept::new(directory);
            let (entry, moved) = (tree.entry.clone(), tree.base.join("moved"));
            beside::on("entry", move |at| {
                if at == "remove" {
                    std::fs::rename(&entry, &moved).unwrap();
                }
            });
            let e = tree.remove().unwrap_err();
            assert!(e.contains("os error 2)"), "directory {directory}: {e}");
        }
        // A file added after the directory was listed.
        let tree = Swept::new(true);
        let late = tree.entry.join("late");
        beside::on("entry", move |at| {
            if at == "remove" {
                std::fs::write(&late, "x").unwrap();
            }
        });
        assert!(tree.remove().unwrap_err().contains("os error 39"));
        // A file with another name, even when someone else removes the name being swept.
        for beaten in [false, true] {
            let tree = Swept::new(false);
            std::fs::hard_link(&tree.entry, tree.base.join("second")).unwrap();
            let entry = tree.entry.clone();
            beside::on("entry", move |at| {
                if at == "remove" && beaten {
                    take_away(&entry);
                }
            });
            assert!(tree.remove().is_err(), "beaten {beaten}");
        }
        // The traversal limit.
        let tree = Swept::new(true);
        let (parent, name) = pinned_parent(&tree.root).unwrap();
        let uid = unsafe { libc::geteuid() };
        let e = walk(parent.as_raw_fd(), &name, uid, None, &mut 1).unwrap_err();
        assert!(e.to_string().contains("traversal limit"), "{e}");
        // A directory that cannot be read; root reads every directory.
        if uid != 0 {
            let tree = Swept::new(true);
            let closed = tree.root.join("closed");
            let mut unreadable = std::fs::DirBuilder::new();
            unreadable.mode(0o000).create(&closed).unwrap();
            let e = tree.remove().unwrap_err();
            std::fs::remove_dir(&closed).unwrap();
            assert!(e.contains("os error 13"), "EACCES: {e}");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relationship_sweeps_remove_only_the_released_users_scratch_then_clear_startup_leftovers() {
        let dir = std::env::temp_dir().join(format!("tico-scratch-{}", uuid::Uuid::new_v4()));
        let root = dir.join(crate::sessions::RELATIONSHIP_RUNS);
        let scratch = root.join("interrupted-attempt");
        let uid = unsafe { libc::geteuid() };
        std::fs::create_dir_all(&scratch).unwrap();
        std::fs::write(scratch.join("result"), "old turn").unwrap();
        sweep_relationship_user(&root, uid + 1).unwrap();
        assert!(scratch.exists());
        sweep_relationship_user(&root, uid).unwrap();
        assert!(!scratch.exists());
        std::fs::create_dir(&scratch).unwrap();
        crate::sessions::TurnScratch::sweep_relationships(&root).unwrap();
        assert!(!root.exists());
        std::fs::remove_dir(dir).unwrap();
    }

    /// The supervisor keeps an owner-only sidecar in a bot's `.git` (gitlocks.rs `tico-lock-recovery`); the share,
    /// run as the bot, cannot open it. On Nov 9 every turn on a new hosted company's Bot computer stopped with
    /// "cannot share the bot workspace with its turn user" for that one file. An inode it may not read is not its to
    /// widen, so the share skips it and widens the rest.
    #[test]
    fn an_unreadable_inode_in_the_workspace_does_not_stop_the_share() {
        use std::os::unix::fs::PermissionsExt;
        let root =
            std::env::temp_dir().join(format!("tico-share-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(root.join(".git")).unwrap();
        let sidecar = root.join(".git/tico-lock-recovery");
        std::fs::write(&sidecar, "").unwrap();
        std::fs::set_permissions(&sidecar, std::fs::Permissions::from_mode(0o000)).unwrap();
        let note = root.join("notes.md");
        std::fs::write(&note, "x").unwrap();
        std::fs::set_permissions(&note, std::fs::Permissions::from_mode(0o600)).unwrap();
        let shared = share_workspace_blocking(std::slice::from_ref(&root));
        let mode = std::fs::metadata(&note).unwrap().permissions().mode() & 0o777;
        std::fs::set_permissions(&sidecar, std::fs::Permissions::from_mode(0o600)).unwrap();
        std::fs::remove_dir_all(&root).unwrap();
        shared.unwrap();
        assert_eq!(mode, 0o660);
    }
    fn share_tree(files: usize) -> PathBuf {
        use std::os::unix::fs::PermissionsExt;
        let root =
            std::env::temp_dir().join(format!("tico-share-{}", uuid::Uuid::new_v4().simple()));
        for n in 0..files {
            let dir = root.join(format!("src/d{}", n / 100));
            std::fs::create_dir_all(&dir).unwrap();
            let file = dir.join(format!("f{n}.rs"));
            std::fs::write(&file, "x").unwrap();
            std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600)).unwrap();
        }
        root
    }

    /// A checkout shared by an earlier turn is not written again: its files keep their change time, and one named
    /// twice (a chat's main and execution path) is walked once.
    #[test]
    fn a_shared_checkout_is_not_changed_again() {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let root = share_tree(3);
        let file = root.join("src/d0/f1.rs");
        share_workspace_blocking(&[root.clone(), root.clone()]).unwrap();
        let mode = std::fs::metadata(&file).unwrap().permissions().mode() & 0o777;
        let before = std::fs::metadata(&file).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(20));
        share_workspace_blocking(&[root.clone(), root.clone()]).unwrap();
        let after = std::fs::metadata(&file).unwrap();
        std::fs::remove_dir_all(&root).unwrap();
        assert_eq!(mode, 0o660);
        assert_eq!(
            (after.ctime(), after.ctime_nsec()),
            (before.ctime(), before.ctime_nsec()),
            "an already shared file was written again"
        );
    }

    #[test]
    fn each_root_is_walked_once_by_its_exact_spelling() {
        let (a, b) = (PathBuf::from("/w/acme"), PathBuf::from("/w/acme-exec"));
        let dot = PathBuf::from("/w/acme/.");
        let paths = [a.clone(), a.clone(), b.clone(), dot.clone()];
        assert_eq!(distinct_roots(&paths), vec![&a, &b, &dot]);
    }

    /// Bench, not run by CI: sharing a 20,000-file checkout named as both main and execution path, first while its
    /// files are owner-only, then again once shared. `cargo test --release bench_share -- --ignored --nocapture`.
    #[test]
    #[ignore]
    fn bench_share_a_checkout_named_twice() {
        let root = share_tree(20_000);
        for pass in ["first share", "already shared"] {
            let began = std::time::Instant::now();
            share_workspace_blocking(&[root.clone(), root.clone()]).unwrap();
            println!("{pass}: {} ms", began.elapsed().as_millis());
        }
        std::fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn only_reserved_non_supervisor_ids_can_be_leased() {
        assert_eq!(parse("10100-10163").unwrap().len(), 64);
        for invalid in [
            "",
            "0-0",
            "10002-10100",
            "10003-10100",
            "10100-10164",
            "10102-10101",
            "10100",
            "10100-10100-10101",
        ] {
            assert!(parse(invalid).is_err(), "{invalid}");
        }
    }
}
