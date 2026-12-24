//! The clean-up a computer runs on its own when its workspace volume runs low (docs/worktrees.md#low-disk). It
//! removes only what nothing can still need, on the workspace's own volume, and stops once the volume is back above
//! the mark:
//!
//! 1. finished tasks' worktrees, through the ordinary cleanup the server asked for (worktrees.rs `act`, which saves
//!    unpushed or uncommitted work first and keeps a tree it cannot save), without the computer's own retry wait;
//! 2. rebuildable folders (worktrees.rs `rebuildable`: Cargo `target`, `node_modules`, pytest caches, virtual
//!    environments) in task folders whose every worktree is a finished task's, owned by a bot, not kept for a
//!    person and not in use, and never one Git tracks or a checkout holding anything unsaved;
//! 3. on Linux, top-level entries of the temp folder untouched for 4 hours under the low mark (24 hours in the daily
//!    sweep) that no process holds open, a bot's scratch clone included, unless another worktree outside the entry
//!    still hangs off a clone in it;
//! 4. on Linux, package caches in the home folder named in HOME_CACHES (pip, uv, npm, Cargo's registry, Go, Gradle,
//!    Maven and the like) that no process holds anything under: the next build downloads what it needs again;
//! 5. `git worktree prune` in Tico's base clones, one at a time under the lock fetches take. Never `git gc`: a
//!    repack of a large clone outlives the runner's Git time limit, leaves partial packs when stopped, and holds
//!    the clone's lock while other bots' worktree steps wait;
//! 6. stale Docker build cache older than 24 hours (`docker builder prune -af --filter until=24h`, 60 s timeout,
//!    best-effort when `docker` is available): never touches containers, volumes or images;
//! 7. session worktrees (`sessions/bot-<slug>/<task>`) of finished tasks, then open tasks idle a day,
//!    only when they hold nothing unsaved (sessions.rs `evict_idle_sessions`): the next turn on the
//!    task checks one out again.
//!
//! Between the low mark and 35% free, steps 3 (with the 24-hour temp cutoff) and 4 alone run at most once a day
//! (`sweep_mark`), so the temp folder and the caches do not grow until the volume is low.
//!
//! Independently of disk pressure, an assignment loss and the daily retry check old generated caches
//! inside unassigned scratch checkouts. A checkout always prevents removing its whole bot data folder.
//!
//! Never touched: an open task's folder under `tasks/`, a folder the server lists nothing for, a home-folder cache
//! outside HOME_CACHES, a git checkout outside the temp folder, bot repositories, Docker containers/volumes/images,
//! and anything on another
//! volume or under a mount point. Before any removal, a path that is, holds or sits inside the runner's state,
//! configuration or subscription profiles, or a sign-in, credential or browser profile in the home folder
//! (HOME_DENY) is refused. Credential-like names in the tree are checked in the same walk that sizes it.
//! Temp entries allow source files named `credentials*` inside scratch checkouts and files inside installed
//! packages. Symlinks into protected locations still keep the tree. Nothing is followed through a symlink,
//! and every path is checked again just before it goes. Each removal is logged with its class and size,
//! and the last run rides on the readiness report (`disk_cleanup`). What is left is for the machine's disk to grow (cloud machines do it on their
//! own) or for a person.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::client::Client;
use crate::env::Env;
use crate::repositories::GB;
use crate::util::{log, text_of, truthy};
use crate::worktrees::{self, Host, Worktrees};

/// At most one clean-up this often: a volume it could not free is not walked again every heartbeat.
pub const CLEAN_EVERY: Duration = Duration::from_secs(30 * 60);
/// A temp entry this long untouched is no longer any running tool's during the daily preventive sweep.
pub const TMP_AGE: f64 = 24.0 * 3600.0;
/// Shorter temp cutoff under the low mark (`<15%` / `10 GB`), so unheld `/tmp` leftovers are reclaimed sooner.
pub const LOW_TMP_AGE: f64 = 4.0 * 3600.0;
/// Untouched age (seconds) after which an unassigned bot's `<bot>.data` folder under workspace may be removed.
pub const ORPHAN_DATA_AGE: f64 = 24.0 * 3600.0;
/// Free space the clean-up aims for above the low mark, so it does not run again an hour later.
const HEADROOM: u64 = 5 * (GB as u64);
/// How long the clean-up waits for a worktree pass, before and after asking for finished trees to go.
const PASS_WAIT: Duration = Duration::from_secs(10 * 60);
/// The only Git maintenance the clean-up runs: dropping registrations of worktrees whose folders are gone is quick
/// and writes nothing large.
pub const MAINTENANCE: &[&str] = &["worktree", "prune"];
/// The only Docker clean-up the low-disk pass runs: stale build cache older than 24 hours. Never touches containers,
/// named volumes or images.
pub const DOCKER_PRUNE: &[&str] = &["builder", "prune", "-af", "--filter", "until=24h"];
/// Maximum time to wait for `docker builder prune`.
const DOCKER_PRUNE_TIMEOUT: Duration = Duration::from_secs(60);

/// At most one preventive sweep of old temp entries and the home folder's package caches this often.
pub const SWEEP_EVERY: Duration = Duration::from_secs(24 * 3600);
/// More entries than this in one tree and a walk cannot vouch for it: it is kept, and the walk stops there.
const WALK_MAX_ENTRIES: u64 = 2_000_000;

/// Package caches in the home folder, relative to it, that the clean-up may remove whole: each is only ever filled
/// again by its tool. Never Cargo's `credentials*`, `bin` or `config*`, Docker's data, Playwright's browsers, or
/// pre-commit's cache, whose hook repositories are git checkouts (a `.git` keeps any tree).
pub const HOME_CACHES: &[&str] = &[
    ".cache/pip",
    ".cache/uv",
    ".cache/pypoetry/cache",
    ".npm/_cacache",
    ".cache/yarn",
    ".yarn/berry/cache",
    ".local/share/pnpm/store",
    ".cache/node-gyp",
    ".cargo/registry/cache",
    ".cargo/registry/src",
    ".cargo/git/checkouts",
    ".cache/go-build",
    "go/pkg/mod/cache/download",
    ".gradle/caches",
    ".m2/repository",
    ".cache/bazel",
    ".cache/sccache",
    ".cache/ccache",
];

/// Home-relative sign-ins, credentials and browser profiles: no removal is one, holds one or sits inside one. A
/// trailing `*` matches the rest of that last name.
pub const HOME_DENY: &[&str] = &[
    ".claude",
    ".claude.json",
    ".codex",
    ".gemini",
    ".config/claude*",
    ".local/share/claude*",
    ".antigravity*",
    ".pi",
    ".config/gh",
    ".git-credentials",
    ".gitconfig",
    ".ssh",
    ".gnupg",
    ".netrc",
    ".npmrc",
    ".yarnrc*",
    ".pypirc",
    ".docker",
    ".aws",
    ".azure",
    ".config/gcloud",
    ".kube",
    ".config/tico",
    ".local/share/keyrings",
    ".password-store",
    ".config/google-chrome",
    ".config/chromium",
    ".mozilla",
    ".cache/google-chrome",
    ".cache/chromium",
    ".cache/ms-playwright",
];

/// Free bytes under which the clean-up runs: 15% of the volume or 10 GB, whichever is larger, but never above a
/// quarter of a small volume or 40 GB of a large one.
pub fn low_mark(total: u64) -> u64 {
    let gb = GB as u64;
    (total / 100 * 15).max(10 * gb).min(total / 4).min(40 * gb)
}

/// Free bytes under which the daily sweep of old temp entries and the home folder's package caches runs: 35% of the
/// volume.
pub fn sweep_mark(total: u64) -> u64 {
    total / 100 * 35
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Class {
    Tmp,
    FinishedTaskCache,
    OrphanedBotData,
    MigratedCache,
    HomeCache,
    Git,
    DockerBuildCache,
    IdleSession,
}

impl Class {
    pub fn name(self) -> &'static str {
        match self {
            Class::Tmp => "tmp",
            Class::FinishedTaskCache => "finished_task_cache",
            Class::OrphanedBotData => "orphaned_bot_data",
            Class::MigratedCache => "migrated_cache",
            Class::HomeCache => "home_cache",
            Class::Git => "git",
            Class::DockerBuildCache => "docker_build_cache",
            Class::IdleSession => "idle_session_worktree",
        }
    }
}

/// What a task folder (`tasks/<task-short>`) is to the clean-up, from the worktree links the server lists there.
/// Only `Closed` is cleaned; a folder the server lists nothing for is not in the map and is not cleaned either.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FolderState {
    /// A turn could be in it: one of its bots in its main lane or on its task, or any turn on its task.
    Running,
    /// A person's checkout, or a tree the cleanup kept for a person (a refused or given-up cleanup).
    Kept,
    /// Its task is open (a removed link on an open task included).
    Open,
    /// Every link in it is a finished task's, owned by a bot that is not running there.
    Closed,
}

impl FolderState {
    fn rank(self) -> u8 {
        match self {
            FolderState::Running => 4,
            FolderState::Kept => 3,
            FolderState::Open => 2,
            FolderState::Closed => 1,
        }
    }
}

#[derive(Debug, Clone)]
pub struct Folder {
    pub state: FolderState,
    /// (bot, task) of each link in the folder, whose locks are held while anything in it goes.
    pub owners: Vec<(String, String)>,
    /// Each link's path, whose tico CLI task lock (worktrees.rs `locked`) is held too.
    pub paths: Vec<String>,
}

/// Each task folder the server's worktree rows name, and whether a turn could be in it (`busy(bot, task)`).
pub fn folder_states(rows: &[Value], busy: impl Fn(&str, &str) -> bool) -> HashMap<String, Folder> {
    let mut out: HashMap<String, Folder> = HashMap::new();
    for row in rows {
        let path = text_of(&row["path"]);
        let mut parts = Path::new(&path).components();
        let (Some(Component::Normal(top)), Some(Component::Normal(name))) =
            (parts.next(), parts.next())
        else {
            continue;
        };
        if top != "tasks" {
            continue;
        }
        let owner = text_of(&row["owner"]);
        let bot = owner.strip_prefix("bot:").unwrap_or("").to_string();
        let task = text_of(&row["task_id"]);
        let d = worktrees::detail(row);
        let state = if bot.is_empty() {
            FolderState::Kept
        } else if busy(&bot, &task) {
            FolderState::Running
        } else if !worktrees::closed(row) {
            FolderState::Open
        } else if truthy(d.get("cleanup_gave_up")) || truthy(d.get("error")) {
            FolderState::Kept
        } else {
            FolderState::Closed
        };
        let folder = out
            .entry(name.to_string_lossy().into_owned())
            .or_insert(Folder {
                state,
                owners: vec![],
                paths: vec![],
            });
        if state.rank() > folder.state.rank() {
            folder.state = state;
        }
        if !bot.is_empty() && !folder.owners.contains(&(bot.clone(), task.clone())) {
            folder.owners.push((bot, task));
        }
        folder.paths.push(path);
    }
    out
}

/// The runner's session worktrees, as the clean-up's last step may take them away (sessions.rs).
pub trait Sessions: Send + Sync + 'static {
    /// Remove clean session worktrees of finished tasks, then open tasks idle a day, until
    /// `enough`; each one removed, with the bytes it freed on the workspace volume.
    fn evict_idle<'a>(
        &'a self,
        enough: &'a (dyn Fn() -> bool + Send + Sync),
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Vec<(PathBuf, u64)>> + Send + 'a>>;
}

/// Bytes removing `path` would free on the volume `workspace` is on; 0, so it is kept, for anything on another
/// volume, a symlink, or a tree holding a mount point or a live file (socket, pipe, device): a recursive removal
/// would reach into the mounted volume. A mount point the volume check cannot see (a bind mount from the same
/// volume) is found in the mount table, and a tree with a folder or entry that could not be read is kept too.
pub fn size_on(path: &Path, workspace: &Path) -> u64 {
    let table = if cfg!(target_os = "linux") {
        std::fs::read_to_string("/proc/self/mountinfo").ok()
    } else {
        Some(String::new())
    };
    size_with_mounts(path, workspace, table.as_deref())
}

/// `size_on` with the mount table's text (`/proc/self/mountinfo` lines); None, when it could not be read, keeps it.
fn size_with_mounts(path: &Path, workspace: &Path, table: Option<&str>) -> u64 {
    let Some(table) = table else {
        return 0;
    };
    match (device(path), real_root(workspace).and_then(|w| device(&w))) {
        (Some(d), Some(w)) if d == w && !is_symlink(path) => {
            let Ok(real) = path.canonicalize() else {
                return 0;
            };
            if mount_points(table).any(|m| m.starts_with(&real)) {
                return 0;
            }
            let tree = walk(path, w, None);
            if tree.mount || tree.special || tree.unread || tree.capped {
                0
            } else {
                tree.bytes
            }
        }
        _ => 0,
    }
}

/// The mount point of each line of a `/proc/self/mountinfo` text (its fifth field, octal escapes undone).
fn mount_points(table: &str) -> impl Iterator<Item = PathBuf> + '_ {
    table.lines().filter_map(|line| {
        let field = line.split(' ').nth(4)?;
        let mut out = Vec::with_capacity(field.len());
        let b = field.as_bytes();
        let mut i = 0;
        while i < b.len() {
            let octal = b.get(i + 1..i + 4).and_then(|d| {
                std::str::from_utf8(d)
                    .ok()
                    .and_then(|d| u8::from_str_radix(d, 8).ok())
            });
            match (b[i], octal) {
                (b'\\', Some(c)) => {
                    out.push(c);
                    i += 4;
                }
                (c, _) => {
                    out.push(c);
                    i += 1;
                }
            }
        }
        Some(PathBuf::from(std::ffi::OsString::from_vec(out)))
    })
}

/// Where the clean-up may look, and what it must leave.
#[derive(Debug, Clone, Default)]
pub struct Scope {
    pub workspace: PathBuf,
    /// None when the server's worktree rows could not be read: then no task folder is touched.
    pub folders: Option<HashMap<String, Folder>>,
    pub temps: Vec<PathBuf>,
    /// Paths a process holds open (files, working folders, mapped files); None where they cannot be read, and then
    /// the temp folder is left alone.
    pub held: Option<HashSet<PathBuf>>,
    /// Folders never removed nor removed from: the runner's state, configuration and subscription profiles.
    pub keep: Vec<PathBuf>,
    /// The home folder: its HOME_CACHES may go (only while `held` is known) and its HOME_DENY never do.
    pub home: Option<PathBuf>,
    pub now: f64,
    /// Which sweep is running: `Sweep::Daily` keeps a 24-hour temp cutoff; `Sweep::Low` shortens it to 4 hours.
    pub sweep: Sweep,
    /// Workspace folder names (`bot-*` / `emp-*`) of bots currently assigned to this computer; None skips orphaned
    /// `*.data` cleanup.
    pub assigned_dirs: Option<HashSet<String>>,
}

#[derive(Debug, Clone)]
pub struct Candidate {
    pub class: Class,
    pub path: PathBuf,
    /// Bytes the removal frees, as planned.
    pub bytes: u64,
    /// Newest modification time in it (epoch seconds).
    pub newest: f64,
    /// The task folder it is in, whose owners' locks are held while it goes.
    pub folder: Option<String>,
    /// The git checkout it is inside, which Git must show holds nothing of it and nothing unsaved.
    pub checkout: Option<PathBuf>,
}

#[derive(Default)]
struct Tree {
    /// What removing it frees: blocks of files no other hard link keeps.
    bytes: u64,
    newest: f64,
    /// A socket, pipe or device: something live, never a leftover.
    special: bool,
    /// Something another user owns, which this user cannot remove anyway.
    foreign: bool,
    /// It is on another volume, or a folder in it is (a mount point): not descended into, never removed.
    mount: bool,
    /// A `.git` in it: a checkout, never a leftover outside the temp folder.
    git: bool,
    /// A clone in it that a worktree outside it still uses (`.git/worktrees/<name>/gitdir` naming a `.git` that is
    /// there): removing it would break that worktree.
    linked: bool,
    /// A folder or entry in it could not be read: what it holds is unknown.
    unread: bool,
    /// It has more than WALK_MAX_ENTRIES entries: the walk stopped, and what it holds is unknown.
    capped: bool,
    hardlinked: bool,
    /// A sign-in or credential may be in it (`Guard`): an entry named like one, or a symlink into a denied folder.
    secret: bool,
}

impl Tree {
    /// Nothing in it rules the removal out (`foreign` only matters for the temp folder and home caches).
    fn plain(&self) -> bool {
        self.plain_tmp() && !self.git
    }

    /// Nothing in it rules out a temp entry's removal: a stale scratch clone may go, one another worktree uses may not.
    fn plain_tmp(&self) -> bool {
        !self.special && !self.mount && !self.linked && !self.unread && !self.capped && !self.secret
    }
}

/// What a walk ahead of a removal also looks for: sign-in and credential names and denied symlink targets.
#[derive(Clone, Copy)]
struct Guard<'a> {
    deny: &'a Deny,
    context: SecretContext,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum SecretContext {
    /// Rebuildable folders and home caches keep sign-in names even inside packages.
    Cache,
    /// An orphaned bot data folder can still hold personal files.
    Orphan,
    /// Temp entries allow installed package contents and a scratch checkout's credential-related source.
    Temp,
}

fn mtime(meta: &std::fs::Metadata) -> f64 {
    meta.mtime() as f64 + meta.mtime_nsec() as f64 / 1e9
}

/// The volume `path` itself is on, the path not followed if a symlink.
fn device(path: &Path) -> Option<u64> {
    path.symlink_metadata().ok().map(|m| m.dev())
}

/// Size and age of everything under `root` on volume `dev`, symlinks never followed (a symlink counts as itself
/// only), folders on another volume never entered, at most WALK_MAX_ENTRIES entries; with a `guard`, whether it may
/// hold a sign-in or credential too.
fn walk(root: &Path, dev: u64, guard: Option<Guard>) -> Tree {
    walk_capped(root, dev, guard, WALK_MAX_ENTRIES)
}

fn walk_capped(root: &Path, dev: u64, guard: Option<Guard>, cap: u64) -> Tree {
    let mut tree = Tree::default();
    let uid = unsafe { libc::geteuid() };
    let Ok(meta) = root.symlink_metadata() else {
        return tree;
    };
    let mut stack = vec![(root.to_path_buf(), meta, false)];
    let mut seen = 0u64;
    while let Some((path, meta, mut credential_source_tree)) = stack.pop() {
        seen += 1;
        if seen > cap {
            tree.capped = true;
            break;
        }
        let kind = meta.file_type();
        tree.newest = tree.newest.max(mtime(&meta));
        tree.foreign |= meta.uid() != uid;
        tree.git |= path != root && path.file_name().is_some_and(|n| n == ".git");
        tree.linked |= linked_elsewhere(root, &path, &kind);
        if let Some(g) = guard {
            credential_source_tree |= g.context == SecretContext::Temp
                && kind.is_dir()
                && path
                    .file_name()
                    .is_some_and(|n| n.eq_ignore_ascii_case("credentials"))
                && in_checkout(root, &path)
                && !in_temp_package(root, &path, &kind);
            if secret_in(root, &path, &kind, g, credential_source_tree) {
                // Kept whatever else is in it: the rest of the walk would not change that.
                tree.secret = true;
                break;
            }
        }
        if meta.dev() != dev {
            tree.mount = true;
            continue;
        }
        if kind.is_socket() || kind.is_fifo() || kind.is_block_device() || kind.is_char_device() {
            tree.special = true;
        } else if kind.is_file() {
            if meta.nlink() <= 1 {
                tree.bytes += meta.blocks() * 512;
            } else {
                tree.hardlinked = true;
            }
        } else if kind.is_dir() {
            let Ok(entries) = std::fs::read_dir(&path) else {
                tree.unread = true;
                continue;
            };
            for entry in entries {
                match entry.and_then(|e| e.path().symlink_metadata().map(|m| (e.path(), m))) {
                    Ok((path, meta)) => stack.push((path, meta, credential_source_tree)),
                    Err(_) => tree.unread = true,
                }
            }
        }
    }
    tree
}

/// Whether `path` (of type `kind`, never followed) is a clone's worktree registration (`.git/worktrees/<name>`) whose
/// worktree is outside `root` and still there. One whose `gitdir` is missing, empty, a symlink or not a plain file,
/// or names something there that cannot be resolved, counts as one. Both sides are resolved before they are
/// compared, so a relative `gitdir` climbing out with `..` is outside.
fn linked_elsewhere(root: &Path, path: &Path, kind: &std::fs::FileType) -> bool {
    let Some(registry) = path.parent() else {
        return false;
    };
    if !kind.is_dir()
        || registry.file_name().is_none_or(|n| n != "worktrees")
        || registry
            .parent()
            .and_then(Path::file_name)
            .is_none_or(|n| n != ".git")
    {
        return false;
    }
    let gitdir = path.join("gitdir");
    if !gitdir
        .symlink_metadata()
        .is_ok_and(|m| m.file_type().is_file())
    {
        return true;
    }
    let Ok(gitdir) = std::fs::read_to_string(&gitdir) else {
        return true;
    };
    let trimmed = gitdir.trim();
    if trimmed.is_empty() {
        return true;
    }
    let to = PathBuf::from(trimmed);
    let to = if to.is_absolute() { to } else { path.join(to) };
    // A worktree that is gone no longer needs the clone.
    if to.symlink_metadata().is_err() {
        return false;
    }
    let real_root = root.canonicalize().unwrap_or_else(|_| root.to_path_buf());
    !to.canonicalize()
        .is_ok_and(|real| real.starts_with(&real_root))
}

fn is_symlink(p: &Path) -> bool {
    p.symlink_metadata()
        .is_ok_and(|m| m.file_type().is_symlink())
}

/// `root` itself, resolved, when it is a real folder that is not a symlink.
fn real_root(root: &Path) -> Option<PathBuf> {
    if is_symlink(root) || !root.is_dir() {
        return None;
    }
    root.canonicalize().ok()
}

/// `relative` under `root` with no component a symlink, resolved; None otherwise.
fn under(root: &Path, relative: &str) -> Option<PathBuf> {
    let mut path = root.to_path_buf();
    for part in Path::new(relative).components() {
        let Component::Normal(name) = part else {
            return None;
        };
        path.push(name);
        if is_symlink(&path) {
            return None;
        }
    }
    path.is_dir().then_some(path)
}

pub(crate) fn held_under(path: &Path, held: &HashSet<PathBuf>) -> bool {
    held.iter().any(|h| h.starts_with(path))
}

/// Lowercased, so a case-insensitive volume's `~/.SSH` is still `~/.ssh`; `.` and `..` undone by their text.
fn folded(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for part in path.components() {
        match part {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str().to_string_lossy().to_lowercase()),
        }
    }
    out
}

/// `path` as written and, when it resolves, as resolved, both folded.
fn forms(path: &Path) -> Vec<PathBuf> {
    let mut out = vec![folded(path)];
    if let Ok(real) = path.canonicalize() {
        out.push(folded(&real));
    }
    out
}

/// What no removal may be, hold or sit inside: the runner's state, configuration and profiles (`Scope::keep`) and the
/// home folder's HOME_DENY.
#[derive(Debug, Clone, Default)]
pub struct Deny {
    keep: Vec<PathBuf>,
    homes: Vec<PathBuf>,
}

impl Deny {
    pub fn of(scope: &Scope) -> Deny {
        Deny {
            keep: scope.keep.iter().flat_map(|k| forms(k)).collect(),
            homes: scope.home.iter().flat_map(|h| forms(h)).collect(),
        }
    }

    /// Whether `path`, as written or resolved, is, holds or sits inside anything denied.
    pub fn refuses(&self, path: &Path) -> bool {
        forms(path).iter().any(|p| {
            self.keep
                .iter()
                .any(|k| k.starts_with(p) || p.starts_with(k))
                || self
                    .homes
                    .iter()
                    .any(|h| HOME_DENY.iter().any(|d| home_denied(p, h, d)))
        })
    }
}

/// Whether folded `path` is, holds or sits inside the home-relative `entry` (a trailing `*` matches the rest of its
/// last name). A folder that could hold a match counts as holding one.
fn home_denied(path: &Path, home: &Path, entry: &str) -> bool {
    let entry = Path::new(entry);
    let (Some(last), parent) = (entry.file_name(), entry.parent()) else {
        return true;
    };
    let folder = home.join(parent.unwrap_or(Path::new("")));
    if folder.starts_with(path) {
        return true;
    }
    let Some(Component::Normal(name)) = path
        .strip_prefix(&folder)
        .ok()
        .and_then(|rest| rest.components().next())
    else {
        return false;
    };
    let (name, last) = (name.to_string_lossy(), last.to_string_lossy());
    match last.strip_suffix('*') {
        Some(prefix) => name.starts_with(prefix),
        None => name == last,
    }
}

/// A name only a sign-in, credential, private key or browser profile goes by, wherever it is.
fn secret_name(n: &str) -> bool {
    [
        "cookies",
        "login data",
        "local state",
        ".credentials.json",
        "auth.json",
        "hosts.yml",
    ]
    .contains(&n)
        || n.starts_with("credentials")
        || ["id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"]
            .iter()
            .any(|k| n.starts_with(k))
}

/// A package archive or build output, named after its package (`tiktoken-0.7.0.whl`, `jsonwebtoken-9.3.0.crate`,
/// `libjsonwebtoken-1a2b.rlib`), never a token itself.
const PACKAGE_FILES: &[&str] = &[
    ".whl", ".crate", ".tgz", ".tar.gz", ".zip", ".rlib", ".rmeta", ".d",
];

/// A file name a token or key may go by, and also many a package's source (`tokenize.js`, certifi's `cacert.pem`).
fn loose_secret_name(n: &str) -> bool {
    !PACKAGE_FILES.iter().any(|ext| n.ends_with(ext))
        && (n.contains("token")
            || n.starts_with("id_")
            || n.ends_with(".pem")
            || n.ends_with(".key"))
}

/// Rebuildable caches can start below a package container. Their looser path check applies
/// only to the token and key hints, never to sign-in names.
fn in_cache_package(root: &Path, path: &Path) -> bool {
    let Ok(rest) = path.strip_prefix(root) else {
        return false;
    };
    if rest.as_os_str().is_empty() {
        return false;
    }
    let parts: Vec<_> = root
        .components()
        .rev()
        .take(2)
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .chain(rest.parent().into_iter().flat_map(|p| p.components()))
        .map(|c| c.as_os_str().to_string_lossy().to_ascii_lowercase())
        .collect();
    let n = parts.len();
    (0..n).any(|i| match parts[i].as_str() {
        "site-packages" | "dist-packages" => true,
        "node_modules" | "archive-v0" => i + 1 < n,
        "registry" => i + 3 < n && parts[i + 1] == "src",
        _ => false,
    })
}

/// A wheel's installed file list accounts for the path or for a file beneath the directory.
/// Keep entries with missing, unreadable or oversized metadata. Only simple, relative RECORD
/// paths are needed for the credential-like names checked here.
fn wheel_installed(site: &Path, path: &Path, is_dir: bool) -> bool {
    let Ok(relative) = path.strip_prefix(site) else {
        return false;
    };
    let Ok(entries) = std::fs::read_dir(site) else {
        return false;
    };
    entries.take(512).flatten().any(|entry| {
        if !entry
            .file_name()
            .as_encoded_bytes()
            .ends_with(b".dist-info")
            || !entry.file_type().is_ok_and(|kind| kind.is_dir())
        {
            return false;
        }
        let Ok(record) =
            crate::regular_file::text(entry.path().join("RECORD"), crate::regular_file::CONTENT)
        else {
            return false;
        };
        record
            .lines()
            .filter_map(|line| line.split_once(','))
            .any(|(name, _)| {
                let member = Path::new(name);
                member
                    .components()
                    .all(|c| matches!(c, Component::Normal(_)))
                    && (member == relative || (is_dir && member.starts_with(relative)))
            })
    })
}

/// Verify the package root named by the closest node_modules, including npm scopes.
fn npm_installed(modules: &Path, path: &Path) -> bool {
    let Ok(relative) = path.strip_prefix(modules) else {
        return false;
    };
    let mut parts = relative.iter();
    let Some(first) = parts
        .next()
        .and_then(|p| p.to_str())
        .filter(|p| !p.starts_with('.'))
    else {
        return false;
    };
    let name = if first.starts_with('@') {
        let Some(package) = parts.next().and_then(|p| p.to_str()) else {
            return false;
        };
        format!("{first}/{package}")
    } else {
        first.to_owned()
    };
    crate::regular_file::read(
        modules.join(&name).join("package.json"),
        crate::regular_file::CONTENT,
    )
    .ok()
    .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
    .is_some_and(|manifest| manifest["name"].as_str() == Some(name.as_str()))
}

/// Look for actual install metadata wholly within the temp entry. An arbitrary directory
/// under node_modules or site-packages can hold a user's saved credentials.
fn in_temp_package(root: &Path, path: &Path, kind: &std::fs::FileType) -> bool {
    path.ancestors()
        .skip(1)
        .take_while(|dir| dir.starts_with(root))
        .find_map(|dir| match dir.file_name().and_then(|n| n.to_str()) {
            Some("node_modules") => Some(npm_installed(dir, path)),
            Some("site-packages" | "dist-packages") => {
                Some(wheel_installed(dir, path, kind.is_dir()))
            }
            _ => None,
        })
        .unwrap_or(false)
}

fn credential_source_name(name: &str) -> bool {
    [".py", ".pyc", ".ts", ".rs", ".md", ".py.json"]
        .iter()
        .any(|ext| name.ends_with(ext))
}

/// Whether the file at `path` sits inside a git checkout below `root` or at it: a folder from `root` down to the
/// file's own holds a `.git` that is no symlink. `root` itself, when a file, is in none.
fn in_checkout(root: &Path, path: &Path) -> bool {
    path != root
        && path
            .ancestors()
            .skip(1)
            .take_while(|a| a.starts_with(root))
            .any(|a| {
                a.join(".git")
                    .symlink_metadata()
                    .is_ok_and(|m| !m.file_type().is_symlink())
            })
}

/// Whether the entry at `path` under `root` may be or lead to a sign-in or credential (`Guard`). A symlink that
/// cannot be read counts as one.
fn secret_in(
    root: &Path,
    path: &Path,
    kind: &std::fs::FileType,
    g: Guard,
    credential_source_tree: bool,
) -> bool {
    let n = path
        .file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .to_lowercase();
    if credential_source_tree && !(kind.is_dir() || (kind.is_file() && credential_source_name(&n)))
    {
        return true;
    }
    let packages = || match g.context {
        SecretContext::Cache => in_cache_package(root, path),
        SecretContext::Temp => {
            !credential_source_tree && !kind.is_symlink() && in_temp_package(root, path, kind)
        }
        SecretContext::Orphan => false,
    };
    let temp = g.context == SecretContext::Temp;
    if secret_name(&n) {
        // A package manifest does not explain browser databases copied into a dependency.
        if matches!(n.as_str(), "login data" | "local state") || (n == "cookies" && !kind.is_dir())
        {
            return true;
        }
        let credential_source = (kind.is_dir() && n == "credentials" && credential_source_tree)
            || (kind.is_file()
                && n.starts_with("credentials")
                && credential_source_name(&n)
                && in_checkout(root, path));
        if !(temp && (packages() || credential_source)) {
            return true;
        }
    } else if !kind.is_dir()
        && loose_secret_name(&n)
        && !packages()
        && !(temp && in_checkout(root, path))
    {
        return true;
    }
    if kind.is_symlink() {
        let Ok(to) = std::fs::read_link(path) else {
            return true;
        };
        let to = path.parent().map_or(to.clone(), |p| p.join(&to));
        return g.deny.refuses(&to);
    }
    false
}

/// The runner's own temp entries and system dot entries are kept.
fn protected_temp_name(name: &str) -> bool {
    name.starts_with('.')
        || crate::temp_names::PROTECTED
            .iter()
            .any(|prefix| name.starts_with(prefix))
}

/// Each HOME_CACHES folder under `home` that is there, reached through no symlink, on volume `dev`.
fn home_caches(home: &Path, dev: u64) -> Vec<PathBuf> {
    HOME_CACHES
        .iter()
        .filter_map(|rel| under(home, rel))
        .filter(|p| device(p) == Some(dev))
        .collect()
}

/// The workspace folder and its volume.
fn workspace_device(scope: &Scope) -> Option<(PathBuf, u64)> {
    let ws = real_root(&scope.workspace)?;
    let dev = device(&ws)?;
    Some((ws, dev))
}

/// The bot workspace stem (`bot-*` or `emp-*`) of a top-level `<stem>.data` folder, if it matches that convention.
fn orphan_data_stem(path: &Path) -> Option<&str> {
    let name = path.file_name()?.to_str()?;
    let stem = name.strip_suffix(".data")?;
    (stem.starts_with("bot-") || stem.starts_with("emp-")).then_some(stem)
}

/// The nearest git checkout holding `dir`, looked for up to and including its task folder.
fn checkout_of(dir: &Path, folder: &Path) -> Option<PathBuf> {
    let mut at = dir.parent()?;
    loop {
        if at.join(".git").symlink_metadata().is_ok() {
            return Some(at.to_path_buf());
        }
        if at == folder {
            return None;
        }
        at = at.parent().filter(|p| p.starts_with(folder))?;
    }
}

/// What the clean-up would remove, in the order it goes. Read-only.
pub fn plan(scope: &Scope) -> Vec<Candidate> {
    let mut out = vec![];
    let Some((ws, dev)) = workspace_device(scope) else {
        return out;
    };
    let deny = Deny::of(scope);
    if let (Some(folders), Some(tasks)) = (&scope.folders, under(&ws, "tasks")) {
        let mut finished = vec![];
        if let Ok(entries) = std::fs::read_dir(&tasks) {
            for entry in entries.flatten() {
                let name = entry.file_name().to_string_lossy().into_owned();
                let folder = entry.path();
                if name.starts_with('.')
                    || is_symlink(&folder)
                    || !folder.is_dir()
                    || deny.refuses(&folder)
                    || device(&folder) != Some(dev)
                {
                    continue;
                }
                // A folder the server lists nothing for may be anything (a retired computer lists nothing at all).
                if folders.get(&name).map(|f| f.state) != Some(FolderState::Closed) {
                    continue;
                }
                let (mut caches, mut checkouts) = (vec![], vec![]);
                worktrees::scratch(&folder, 1, &mut caches, &mut checkouts);
                for dir in caches {
                    if scope.held.as_ref().is_some_and(|h| held_under(&dir, h))
                        || deny.refuses(&dir)
                    {
                        continue;
                    }
                    let tree = walk(
                        &dir,
                        dev,
                        Some(Guard {
                            deny: &deny,
                            context: SecretContext::Cache,
                        }),
                    );
                    if !tree.plain() {
                        continue;
                    }
                    let checkout = checkout_of(&dir, &folder);
                    finished.push(Candidate {
                        class: Class::FinishedTaskCache,
                        path: dir,
                        bytes: tree.bytes,
                        newest: tree.newest,
                        folder: Some(name.clone()),
                        checkout,
                    });
                }
            }
        }
        finished.sort_by_key(|a| std::cmp::Reverse(a.bytes));
        out.extend(finished);
    }
    if let Some(held) = &scope.held {
        let cutoff = scope.now - scope.sweep.tmp_age();
        for root in scope
            .temps
            .iter()
            .filter_map(|t| real_root(t))
            .filter(|r| device(r) == Some(dev))
        {
            let Ok(entries) = std::fs::read_dir(&root) else {
                continue;
            };
            let mut found = vec![];
            for entry in entries.flatten() {
                let name = entry.file_name().to_string_lossy().into_owned();
                let path = entry.path();
                if protected_temp_name(&name)
                    || is_symlink(&path)
                    || deny.refuses(&path)
                    || held_under(&path, held)
                {
                    continue;
                }
                let tree = walk(
                    &path,
                    dev,
                    Some(Guard {
                        deny: &deny,
                        context: SecretContext::Temp,
                    }),
                );
                if !tree.plain_tmp() || tree.foreign || tree.newest >= cutoff {
                    continue;
                }
                found.push(Candidate {
                    class: Class::Tmp,
                    path,
                    bytes: tree.bytes,
                    newest: tree.newest,
                    folder: None,
                    checkout: None,
                });
            }
            found.sort_by(|a, b| a.newest.total_cmp(&b.newest));
            out.extend(found);
        }
    }
    // Orphaned `<bot>.data` folders left behind after a bot moved to another Base (or was archived).
    if let (Some(held), Some(assigned)) = (&scope.held, &scope.assigned_dirs) {
        let cutoff = scope.now - ORPHAN_DATA_AGE;
        let mut found = vec![];
        if let Ok(entries) = std::fs::read_dir(&ws) {
            for entry in entries.flatten() {
                let path = entry.path();
                let Some(stem) = orphan_data_stem(&path) else {
                    continue;
                };
                if assigned.contains(stem)
                    || is_symlink(&path)
                    || deny.refuses(&path)
                    || held_under(&path, held)
                {
                    continue;
                }
                let tree = walk(
                    &path,
                    dev,
                    Some(Guard {
                        deny: &deny,
                        context: SecretContext::Orphan,
                    }),
                );
                if !tree.plain() || tree.foreign || tree.newest >= cutoff {
                    continue;
                }
                found.push(Candidate {
                    class: Class::OrphanedBotData,
                    path,
                    bytes: tree.bytes,
                    newest: tree.newest,
                    folder: None,
                    checkout: None,
                });
            }
        }
        found.sort_by_key(|a| std::cmp::Reverse(a.bytes));
        out.extend(found);
    }
    // Home caches only where what processes hold is known: a build reading one now keeps it.
    if let (Some(held), Some(home)) = (&scope.held, scope.home.as_deref().and_then(real_root)) {
        let mut found = vec![];
        for dir in home_caches(&home, dev) {
            if held_under(&dir, held) || deny.refuses(&dir) {
                continue;
            }
            let tree = walk(
                &dir,
                dev,
                Some(Guard {
                    deny: &deny,
                    context: SecretContext::Cache,
                }),
            );
            if !tree.plain() || tree.foreign || tree.bytes == 0 {
                continue;
            }
            found.push(Candidate {
                class: Class::HomeCache,
                path: dir,
                bytes: tree.bytes,
                newest: tree.newest,
                folder: None,
                checkout: None,
            });
        }
        found.sort_by_key(|a| std::cmp::Reverse(a.bytes));
        out.extend(found);
    }
    out
}

/// Whether Git shows a planned candidate as safe to go: nothing under it tracked or shown as changed, and its
/// checkout clean, holding no ignored files outside build folders and no commits origin lacks (the rule worktrees.rs
/// `clear_task_scratch` keeps a checkout by). Any Git failure keeps it.
pub async fn git_clear(c: &Candidate, env: &Env) -> bool {
    let Some(checkout) = &c.checkout else {
        return true;
    };
    let Ok(rel) = c.path.strip_prefix(checkout) else {
        return false;
    };
    let rel = rel.to_string_lossy().into_owned();
    for args in [
        &["ls-files", "-z", "--", &rel][..],
        &[
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--",
            &rel,
        ],
        &["status", "--porcelain"],
    ] {
        if !worktrees::git(checkout, env, args, true)
            .await
            .is_ok_and(|o| o.stdout.trim_matches('\0').trim().is_empty())
        {
            return false;
        }
    }
    let ignored = worktrees::git(
        checkout,
        env,
        &[
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "-z",
        ],
        true,
    )
    .await;
    if !ignored.is_ok_and(|o| {
        o.stdout
            .split('\0')
            .all(|n| n.is_empty() || worktrees::build_file(n))
    }) {
        return false;
    }
    worktrees::git(
        checkout,
        env,
        &[
            "rev-list",
            "--count",
            "HEAD",
            "--not",
            crate::worktrees::NOT_A_BACKUP,
            "--remotes=origin",
        ],
        true,
    )
    .await
    .is_ok_and(|o| o.stdout.trim() == "0")
}

/// The roots a candidate may be in.
fn roots(scope: &Scope, dev: u64) -> Vec<PathBuf> {
    let mut roots: Vec<PathBuf> = scope
        .temps
        .iter()
        .filter_map(|r| real_root(r))
        .filter(|r| device(r) == Some(dev))
        .collect();
    if let Some(tasks) = real_root(&scope.workspace).and_then(|w| under(&w, "tasks")) {
        roots.push(tasks);
    }
    roots
}

/// Remove one planned candidate after checking it again; the bytes freed on the workspace volume.
pub fn remove(c: &Candidate, scope: &Scope) -> u64 {
    remove_if(c, scope, || true)
}

fn remove_if(c: &Candidate, scope: &Scope, still_idle: impl FnOnce() -> bool) -> u64 {
    let Some((ws, dev)) = workspace_device(scope) else {
        return 0;
    };
    // Still where it was planned: not a symlink, nothing on the way resolved elsewhere, inside a root (a home cache:
    // one of HOME_CACHES itself, and only while what processes hold is known).
    let inside = match c.class {
        Class::Tmp => {
            scope.held.is_some()
                && c.path
                    .file_name()
                    .is_some_and(|n| !protected_temp_name(&n.to_string_lossy()))
                && scope
                    .temps
                    .iter()
                    .filter_map(|root| real_root(root))
                    .any(|root| c.path.parent() == Some(root.as_path()))
        }
        Class::HomeCache => {
            scope.held.is_some()
                && scope
                    .home
                    .as_deref()
                    .and_then(real_root)
                    .is_some_and(|h| home_caches(&h, dev).contains(&c.path))
        }
        Class::MigratedCache => c.checkout.as_ref().is_some_and(|project| {
            c.path.parent() == Some(project.as_path())
                && generated_project(project, &c.path)
                && project
                    .strip_prefix(&ws)
                    .ok()
                    .and_then(|r| r.iter().next())
                    .is_some_and(|dir| unassigned(&ws.join(dir), scope))
        }),
        Class::OrphanedBotData => {
            scope.held.is_some()
                && scope.assigned_dirs.as_ref().is_some_and(|assigned| {
                    c.path.parent() == Some(ws.as_path())
                        && orphan_data_stem(&c.path).is_some_and(|stem| !assigned.contains(stem))
                })
        }
        _ => roots(scope, dev)
            .iter()
            .any(|r| c.path.starts_with(r) && c.path != *r),
    };
    if is_symlink(&c.path)
        || c.path.canonicalize().ok().as_deref() != Some(c.path.as_path())
        || !inside
    {
        return 0;
    }
    let deny = Deny::of(scope);
    if deny.refuses(&c.path) || scope.held.as_ref().is_some_and(|h| held_under(&c.path, h)) {
        return 0;
    }
    // Nothing in it became a checkout (in a temp entry, one another worktree uses), a live file, a mount
    // point or a credential since it was planned.
    let checkout_ok = c.class == Class::Tmp;
    let guard = Guard {
        deny: &deny,
        context: match c.class {
            Class::Tmp => SecretContext::Temp,
            Class::OrphanedBotData => SecretContext::Orphan,
            _ => SecretContext::Cache,
        },
    };
    let tree = walk(&c.path, dev, Some(guard));
    let plain = if checkout_ok {
        tree.plain_tmp()
    } else {
        tree.plain()
    };
    if !plain
        || (checkout_ok && tree.newest >= scope.now - scope.sweep.tmp_age())
        || (matches!(
            c.class,
            Class::Tmp | Class::HomeCache | Class::OrphanedBotData
        ) && tree.foreign)
        || (c.class == Class::MigratedCache && (tree.hardlinked || tree.foreign))
        || (matches!(c.class, Class::OrphanedBotData | Class::MigratedCache)
            && tree.newest >= scope.now - ORPHAN_DATA_AGE)
    {
        return 0;
    }
    if !still_idle() {
        return 0;
    }
    let meta = match c.path.symlink_metadata() {
        Ok(m) => m,
        Err(_) => return 0,
    };
    // remove_dir_all never follows a symlink, even one swapped in meanwhile.
    let gone = if meta.is_dir() {
        std::fs::remove_dir_all(&c.path)
    } else {
        std::fs::remove_file(&c.path)
    };
    match gone {
        Ok(()) => tree.bytes,
        // Partly removed: what is left is measured.
        Err(_) => tree.bytes.saturating_sub(walk(&c.path, dev, None).bytes),
    }
}

/// Every path a process this user can see holds: open files, working folders, programs and mapped files (Linux
/// `/proc`). None elsewhere.
pub fn held_paths() -> Option<HashSet<PathBuf>> {
    let proc = Path::new("/proc");
    if !cfg!(target_os = "linux") || !proc.join("self").exists() {
        return None;
    }
    let mut held = HashSet::new();
    let Ok(entries) = std::fs::read_dir(proc) else {
        return None;
    };
    for entry in entries.flatten() {
        if !entry
            .file_name()
            .to_string_lossy()
            .bytes()
            .all(|b| b.is_ascii_digit())
        {
            continue;
        }
        let pid = entry.path();
        let mut add = |link: PathBuf| {
            if let Ok(target) = std::fs::read_link(link) {
                if target.is_absolute() {
                    held.insert(target);
                }
            }
        };
        add(pid.join("cwd"));
        add(pid.join("exe"));
        if let Ok(fds) = std::fs::read_dir(pid.join("fd")) {
            for fd in fds.flatten() {
                add(fd.path());
            }
        }
        if let Ok(maps) = std::fs::read_to_string(pid.join("maps")) {
            for line in maps.lines() {
                if let Some(at) = line.find(" /") {
                    held.insert(PathBuf::from(line[at + 1..].trim_end_matches(" (deleted)")));
                }
            }
        }
    }
    Some(held)
}

/// Bytes, per class, that one clean-up freed.
#[derive(Debug, Default, Clone)]
pub struct Tally {
    pub classes: BTreeMap<Class, (u64, u64)>,
}

impl Tally {
    fn add(&mut self, class: Class, bytes: u64) {
        let e = self.classes.entry(class).or_default();
        e.0 += 1;
        e.1 += bytes;
    }
}

fn label(path: &Path, scope: &Scope) -> String {
    let named = [("workspace", &scope.workspace)]
        .into_iter()
        .chain(scope.temps.iter().map(|t| ("tmp", t)))
        .chain(scope.home.iter().map(|h| ("home", h)));
    for (name, root) in named {
        if let Some(rest) = root
            .canonicalize()
            .ok()
            .and_then(|r| path.strip_prefix(&r).ok().map(Path::to_path_buf))
        {
            return format!("{name}/{}", rest.display());
        }
    }
    path.display().to_string()
}

fn free(workspace: &Path) -> u64 {
    crate::readiness::disk_usage(workspace)
        .map(|d| d.1)
        .unwrap_or(u64::MAX)
}

/// Which clean-up is due (`DiskClean::due`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Sweep {
    /// Below the low mark: every step, at most once per CLEAN_EVERY.
    Low,
    /// Below `sweep_mark` but above the low mark: old temp entries and the home folder's package caches alone, at
    /// most once per SWEEP_EVERY.
    #[default]
    Daily,
}

impl Sweep {
    /// Untouched age (seconds) after which an unheld temp entry may be removed.
    pub fn tmp_age(self) -> f64 {
        match self {
            Sweep::Low => LOW_TMP_AGE,
            Sweep::Daily => TMP_AGE,
        }
    }
}

/// Runs the clean-up when the workspace volume is low, at most once per CLEAN_EVERY, and the daily sweep when it is
/// below `sweep_mark`, at most once per SWEEP_EVERY, one at a time, and keeps the last run's report for readiness.
#[derive(Default)]
pub struct DiskClean {
    last: Mutex<Option<Instant>>,
    last_sweep: Mutex<Option<Instant>>,
    last_generated: Mutex<Option<Instant>>,
    task: Mutex<Option<tokio::task::JoinHandle<()>>>,
    report: Mutex<Option<Value>>,
    /// Live set of workspace folder names (`bot-*` / `emp-*`) currently assigned or active on this computer, updated
    /// on each full heartbeat so async clean-up re-checks the current assignments before removing any `<bot>.data`.
    assigned_dirs: Arc<Mutex<Option<HashSet<String>>>>,
}

impl DiskClean {
    pub fn new() -> DiskClean {
        DiskClean::default()
    }

    /// Update the live set of bot workspace folder names kept on this computer.
    pub fn set_assigned_dirs(&self, dirs: Option<HashSet<String>>) {
        let mut assigned = self.assigned_dirs.lock().unwrap();
        if let (Some(old), Some(new)) = (&*assigned, &dirs) {
            if !old.is_subset(new) {
                *self.last_generated.lock().unwrap() = None;
            }
        }
        *assigned = dirs;
    }

    /// The last clean-up, for readiness `disk_cleanup`.
    pub fn report(&self) -> Option<Value> {
        self.report.lock().unwrap().clone()
    }

    /// The clean-up due at `now` for a volume of `total` bytes with `free` free, its time taken when one is.
    pub fn due(&self, total: u64, free: u64, now: Instant) -> Option<Sweep> {
        let take = |last: &Mutex<Option<Instant>>, every: Duration| {
            let mut last = last.lock().unwrap();
            if last.is_some_and(|at| now.saturating_duration_since(at) < every) {
                return false;
            }
            *last = Some(now);
            true
        };
        if free < low_mark(total) {
            take(&self.last, CLEAN_EVERY).then_some(Sweep::Low)
        } else if free < sweep_mark(total) {
            take(&self.last_sweep, SWEEP_EVERY).then_some(Sweep::Daily)
        } else {
            None
        }
    }

    /// Start the clean-up that is due (`due`), unless one is still running.
    #[allow(clippy::too_many_arguments)]
    pub fn check(
        self: &Arc<Self>,
        workspace: &Path,
        keep: Vec<PathBuf>,
        assigned_dirs: Option<HashSet<String>>,
        client: &Client,
        host: Arc<dyn Host>,
        trees: Arc<Worktrees>,
        sessions: Option<Arc<dyn Sessions>>,
    ) {
        self.set_assigned_dirs(assigned_dirs);
        let Some((total, free_now)) = crate::readiness::disk_usage(workspace) else {
            return;
        };
        let mut task = self.task.lock().unwrap();
        if task.as_ref().is_some_and(|t| !t.is_finished()) {
            return;
        }
        let now = Instant::now();
        let sweep = self.due(total, free_now, now);
        if sweep.is_none() {
            // Revisit after the age grace period, including after an offline move or restart.
            let mut last = self.last_generated.lock().unwrap();
            if last.is_some_and(|at| now.duration_since(at) < SWEEP_EVERY) {
                return;
            }
            *last = Some(now);
        }
        let low = low_mark(total);
        let (me, workspace, client) = (self.clone(), workspace.to_path_buf(), client.clone());
        let live_assigned = self.assigned_dirs.clone();
        *task = Some(tokio::spawn(async move {
            let report = match sweep {
                None => migrated(&workspace, keep, live_assigned, low, free_now).await,
                Some(Sweep::Low) => Some(
                    run(
                        &workspace,
                        keep,
                        live_assigned,
                        &client,
                        host,
                        trees,
                        sessions,
                        low,
                        free_now,
                    )
                    .await,
                ),
                Some(Sweep::Daily) => {
                    daily_sweep(
                        &workspace,
                        keep,
                        live_assigned,
                        low,
                        sweep_mark(total),
                        free_now,
                    )
                    .await
                }
            };
            if let Some(report) = report {
                *me.report.lock().unwrap() = Some(report);
            }
        }));
    }
}

/// The home folder from HOME, when it is an absolute path.
fn home_dir() -> Option<PathBuf> {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|h| h.is_absolute())
}

/// The runner's own folders, resolved where they can be and absolute (a relative one taken from the working folder,
/// as the runner itself reads it), so none is dropped; an empty one names nothing.
fn resolved(keep: Vec<PathBuf>) -> Vec<PathBuf> {
    keep.into_iter()
        .filter(|k| !k.as_os_str().is_empty())
        .filter_map(|k| {
            k.canonicalize().ok().or_else(|| {
                if k.is_absolute() {
                    Some(k.clone())
                } else {
                    std::env::current_dir().ok().map(|cwd| cwd.join(&k))
                }
            })
        })
        .filter(|k| k.is_absolute())
        .collect()
}

/// The temp folders the clean-up looks in: on Linux the process's and `/tmp`, never one inside the Tico install.
fn temp_roots() -> Vec<PathBuf> {
    let mut temps = vec![];
    if cfg!(target_os = "linux") {
        temps.push(std::env::temp_dir());
        if std::env::temp_dir().canonicalize().ok() != Path::new("/tmp").canonicalize().ok() {
            temps.push(PathBuf::from("/tmp"));
        }
    }
    temps.retain(|r| crate::repo_safety::outside_installation(r).is_ok());
    temps
}

/// What the preventive sweep may look at: the temp folders' old entries and the home folder's caches, never a task
/// folder.
pub fn sweep_scope(
    workspace: &Path,
    keep: Vec<PathBuf>,
    temps: Vec<PathBuf>,
    home: Option<PathBuf>,
    held: Option<HashSet<PathBuf>>,
) -> Scope {
    Scope {
        workspace: workspace.to_path_buf(),
        folders: None,
        temps,
        held,
        keep,
        home,
        now: crate::util::epoch_s(),
        sweep: Sweep::Daily,
        assigned_dirs: None,
    }
}

/// Remove the temp entries (oldest first), orphaned bot `.data` folders and home caches (largest first) `scope`
/// plans, until `enough`; each logged and counted. What processes hold is read again (`held`) just before each one
/// goes, and none goes when it cannot be.
fn clean_sweep(
    scope: &Scope,
    enough: &dyn Fn() -> bool,
    held: &dyn Fn() -> Option<HashSet<PathBuf>>,
    assigned: &dyn Fn() -> Option<HashSet<String>>,
) -> Tally {
    let mut tally = Tally::default();
    for c in plan(scope) {
        if enough() {
            break;
        }
        if !matches!(
            c.class,
            Class::Tmp | Class::HomeCache | Class::OrphanedBotData
        ) {
            continue;
        }
        let Some(now_held) = held() else {
            continue;
        };
        let now_assigned = if c.class == Class::OrphanedBotData {
            let Some(a) = assigned() else {
                continue;
            };
            Some(a)
        } else {
            scope.assigned_dirs.clone()
        };
        let fresh = Scope {
            held: Some(now_held),
            assigned_dirs: now_assigned,
            ..scope.clone()
        };
        let freed = remove(&c, &fresh);
        if freed > 0 {
            log(&format!(
                "Tico runner: disk clean-up removed {} {} ({:.1} MB)",
                c.class.name(),
                label(&c.path, scope),
                freed as f64 / 1e6
            ));
            tally.add(c.class, freed);
        }
    }
    tally
}

/// The assignment list includes bots still leased or running here. A missing list or
/// process snapshot is not evidence that the old checkout is idle.
fn unassigned(data: &Path, scope: &Scope) -> bool {
    orphan_data_stem(data).is_some_and(|stem| {
        scope
            .assigned_dirs
            .as_ref()
            .is_some_and(|a| !a.contains(stem))
            && scope.held.as_ref().is_some_and(|h| !held_under(data, h))
    })
}

fn generated_project(project: &Path, path: &Path) -> bool {
    let file = |p: PathBuf| p.symlink_metadata().is_ok_and(|m| m.is_file());
    project
        .join(".git")
        .symlink_metadata()
        .is_ok_and(|m| m.is_file() || m.is_dir())
        && file(project.join("package.json"))
        && file(project.join("package-lock.json"))
        && match path.file_name().and_then(|s| s.to_str()) {
            Some("node_modules") => file(path.join(".package-lock.json")),
            Some(".next") => file(path.join("BUILD_ID")) && file(path.join("build-manifest.json")),
            _ => false,
        }
}

/// Scratch projects live directly in bot-*.data or one or two folders below it.
/// Look for installed dependencies and Next builds, never descending into either.
fn migrated_candidates(scope: &Scope) -> Vec<Candidate> {
    let Some((ws, dev)) = workspace_device(scope) else {
        return vec![];
    };
    let deny = Deny::of(scope);
    let mut out = vec![];
    let mut shared = HashSet::new();
    for base in std::iter::once(&ws).chain(scope.home.iter()) {
        let Ok(entries) = std::fs::read_dir(base) else {
            continue;
        };
        for entry in entries.flatten() {
            let data = entry.path();
            if orphan_data_stem(&data).is_none() || !entry.file_type().is_ok_and(|t| t.is_dir()) {
                continue;
            }
            let eligible = base == &ws && unassigned(&data, scope);
            let mut stack = vec![(data, 0)];
            while let Some((project, depth)) = stack.pop() {
                if device(&project) != Some(dev) || deny.refuses(&project) {
                    continue;
                }
                let Ok(entries) = std::fs::read_dir(&project) else {
                    continue;
                };
                for e in entries.flatten() {
                    let path = e.path();
                    let Ok(kind) = e.file_type() else { continue };
                    if kind.is_symlink() {
                        if let Ok(target) = path.canonicalize() {
                            shared.insert(target);
                        }
                    } else if kind.is_dir()
                        && (e.file_name() == "node_modules" || e.file_name() == ".next")
                    {
                        if eligible
                            && device(&path) == Some(dev)
                            && generated_project(&project, &path)
                        {
                            out.push(Candidate {
                                class: Class::MigratedCache,
                                path,
                                checkout: Some(project.clone()),
                                folder: None,
                                bytes: 0,
                                newest: 0.0,
                            });
                        }
                    } else if depth < 2
                        && kind.is_dir()
                        && !e.file_name().as_encoded_bytes().starts_with(b".")
                    {
                        stack.push((path, depth + 1));
                    }
                }
            }
        }
    }
    out.retain(|c| {
        !shared
            .iter()
            .any(|link| link.starts_with(&c.path) || c.path.starts_with(link))
    });
    out
}

async fn migrated(
    workspace: &Path,
    keep: Vec<PathBuf>,
    assigned: Arc<Mutex<Option<HashSet<String>>>>,
    low: u64,
    before: u64,
) -> Option<Value> {
    if !cfg!(target_os = "linux") || crate::repo_safety::outside_installation(workspace).is_err() {
        return None;
    }
    let names = assigned.lock().unwrap().clone()?;
    let workspace = workspace.to_path_buf();
    let (scope, candidates) = tokio::task::spawn_blocking(move || {
        let mut scope = sweep_scope(&workspace, resolved(keep), vec![], home_dir(), held_paths());
        scope.assigned_dirs = Some(names);
        let candidates = migrated_candidates(&scope);
        (scope, candidates)
    })
    .await
    .ok()?;
    let env = crate::env::process_environment();
    let mut tally = Tally::default();
    for candidate in candidates {
        if !git_clear(&candidate, &env).await {
            continue;
        }
        let original = scope.clone();
        let live = assigned.clone();
        let bytes = tokio::task::spawn_blocking(move || {
            // Scanning a dependency install can take minutes. Recheck the live assignment,
            // open files and shared links after the walk, immediately before removal.
            remove_if(&candidate, &original, || {
                let fresh = Scope {
                    held: held_paths(),
                    assigned_dirs: live.lock().unwrap().clone(),
                    ..original.clone()
                };
                migrated_candidates(&fresh)
                    .iter()
                    .any(|now| now.path == candidate.path)
            })
        })
        .await
        .ok()?;
        if bytes > 0 {
            tally.add(Class::MigratedCache, bytes);
        }
    }
    (!tally.classes.is_empty()).then(|| {
        report(
            &tally,
            before,
            free(&scope.workspace),
            low,
            crate::util::epoch_s(),
        )
    })
}

/// The daily sweep of old temp entries, orphaned bot `.data` folders and home package caches while the volume is
/// below `mark`; its report when it freed anything (an empty one would hide the last real clean-up).
async fn daily_sweep(
    workspace: &Path,
    keep: Vec<PathBuf>,
    live_assigned: Arc<Mutex<Option<HashSet<String>>>>,
    low: u64,
    mark: u64,
    before: u64,
) -> Option<Value> {
    let held = tokio::task::spawn_blocking(held_paths).await.ok().flatten();
    let workspace_ok = crate::repo_safety::outside_installation(workspace).is_ok();
    let mut scope = sweep_scope(workspace, resolved(keep), temp_roots(), home_dir(), held);
    scope.assigned_dirs = live_assigned
        .lock()
        .unwrap()
        .clone()
        .filter(|_| workspace_ok);
    let ws = workspace.to_path_buf();
    let tally = tokio::task::spawn_blocking(move || {
        clean_sweep(&scope, &|| free(&ws) >= mark, &held_paths, &|| {
            live_assigned
                .lock()
                .unwrap()
                .clone()
                .filter(|_| workspace_ok)
        })
    })
    .await
    .unwrap_or_default();
    if tally.classes.is_empty() {
        return None;
    }
    let after = free(workspace);
    crate::util::diagnostic(&format!(
        "Tico runner: disk below 35% free; clearing old temp entries, orphaned bot data and home package caches freed {:.1} GB ({:.1} GB free now)",
        tally.classes.values().map(|v| v.1).sum::<u64>() as f64 / GB,
        after as f64 / GB,
    ));
    Some(report(&tally, before, after, low, crate::util::epoch_s()))
}

/// Every lock that keeps a turn or worktree step out of a task folder while something in it goes: each owner's
/// checkout and task-lane locks (with the owner then shown busy to claims, and checked idle with no turn of any bot
/// on its task), then the tico CLI task lock of every link path. None when any of them is taken.
fn hold_folder(
    folder: &Folder,
    workspace: &Path,
    host: &Arc<dyn Host>,
    trees: &Worktrees,
) -> Option<(Vec<Box<dyn Send>>, Vec<worktrees::TaskLock>, Vec<String>)> {
    let mut guards = vec![];
    let mut marked = vec![];
    let release = |marked: &[String]| {
        for b in marked {
            trees.maintaining.lock().unwrap().remove(b);
        }
    };
    for (bot, task) in &folder.owners {
        let Some(g) = host.try_locks(bot, &format!("task:{task}")) else {
            release(&marked);
            return None;
        };
        guards.push(g);
        // The checkout lock is held, so no worktree pass has this bot marked: the mark is this clean-up's own.
        if trees.maintaining.lock().unwrap().insert(bot.clone()) {
            marked.push(bot.clone());
        }
        if !owners_free(
            std::slice::from_ref(&(bot.clone(), task.clone())),
            host.as_ref(),
        ) {
            release(&marked);
            return None;
        }
    }
    let Some(task_locks) = worktrees::try_locked(workspace, &folder.paths) else {
        release(&marked);
        return None;
    };
    Some((guards, task_locks, marked))
}

/// Whether no owner of a folder has a turn in its main lane or on its task, and no bot has one on any of its tasks.
pub fn owners_free(owners: &[(String, String)], host: &dyn Host) -> bool {
    owners
        .iter()
        .all(|(bot, task)| host.idle(bot, task) && !host.task_busy(task))
}

/// One clean-up; its report.
#[allow(clippy::too_many_arguments)]
async fn run(
    workspace: &Path,
    keep: Vec<PathBuf>,
    live_assigned: Arc<Mutex<Option<HashSet<String>>>>,
    client: &Client,
    host: Arc<dyn Host>,
    trees: Arc<Worktrees>,
    sessions: Option<Arc<dyn Sessions>>,
    low: u64,
    before: u64,
) -> Value {
    log(&format!(
        "Tico runner: disk low ({:.1} GB free, mark {:.1} GB); cleaning up what is safe to remove",
        before as f64 / GB,
        low as f64 / GB
    ));
    let target = low.saturating_add(HEADROOM);
    // Finished tasks' worktrees first, through their usual cleanup (it saves unpushed work or keeps the tree).
    trees.expedite(host.clone(), PASS_WAIT).await;
    let rows = client
        .get("runners/me/worktrees")
        .await
        .ok()
        .and_then(|r| r["worktrees"].as_array().cloned());
    let busy_host = host.clone();
    let folders = rows.map(|rows| {
        folder_states(&rows, |bot, task| {
            !busy_host.idle(bot, task) || busy_host.task_busy(task)
        })
    });
    let temps = temp_roots();
    let workspace_ok = crate::repo_safety::outside_installation(workspace).is_ok();
    let keep = resolved(keep);
    let scope = Scope {
        workspace: workspace.to_path_buf(),
        folders: folders.filter(|_| workspace_ok),
        temps,
        held: tokio::task::spawn_blocking(held_paths).await.ok().flatten(),
        keep,
        home: home_dir(),
        now: crate::util::epoch_s(),
        sweep: Sweep::Low,
        assigned_dirs: live_assigned
            .lock()
            .unwrap()
            .clone()
            .filter(|_| workspace_ok),
    };
    let planned = {
        let s = scope.clone();
        tokio::task::spawn_blocking(move || plan(&s))
            .await
            .unwrap_or_default()
    };
    let env = crate::env::process_environment();
    let mut tally = Tally::default();
    for c in planned {
        if free(workspace) >= target {
            break;
        }
        let folder = c
            .folder
            .as_ref()
            .and_then(|f| scope.folders.as_ref().and_then(|m| m.get(f)));
        let held = match folder {
            Some(f) => match hold_folder(f, workspace, &host, &trees) {
                Some(h) => Some(h),
                None => continue,
            },
            None if c.folder.is_some() => continue,
            None => None,
        };
        let freed = if git_clear(&c, &env).await {
            let (mut s, cand, h, live_a) = (
                scope.clone(),
                c.clone(),
                host.clone(),
                live_assigned.clone(),
            );
            let owners = folder.map(|f| f.owners.clone()).unwrap_or_default();
            // Git took a while: a turn that started meanwhile (a claim already on its way) keeps the folder.
            tokio::task::spawn_blocking(move || {
                if !owners_free(&owners, h.as_ref()) {
                    return 0;
                }
                // A temp entry, home cache or orphaned bot `.data` goes only if no process holds anything under it
                // now, not only at planning: a build or reassigned bot may have opened it since.
                if matches!(
                    cand.class,
                    Class::Tmp | Class::HomeCache | Class::OrphanedBotData
                ) {
                    match held_paths() {
                        Some(now) => s.held = Some(now),
                        None => return 0,
                    }
                }
                if cand.class == Class::OrphanedBotData {
                    match live_a.lock().unwrap().clone().filter(|_| workspace_ok) {
                        Some(now) => s.assigned_dirs = Some(now),
                        None => return 0,
                    }
                }
                remove(&cand, &s)
            })
            .await
            .unwrap_or(0)
        } else {
            0
        };
        if let Some((guards, task_locks, marked)) = held {
            for b in &marked {
                trees.maintaining.lock().unwrap().remove(b);
            }
            drop(task_locks);
            drop(guards);
        }
        if freed > 0 {
            log(&format!(
                "Tico runner: disk clean-up removed {} {} ({:.1} MB)",
                c.class.name(),
                label(&c.path, &scope),
                freed as f64 / 1e6
            ));
            tally.add(c.class, freed);
        }
    }
    if free(workspace) < target {
        git_maintenance(workspace, host.repositories(), &env, &mut tally).await;
    }
    if free(workspace) < target {
        docker_build_cache_prune(workspace, &env, &mut tally).await;
    }
    if let Some(sessions) = sessions {
        idle_sessions(
            sessions.as_ref(),
            &|| free(workspace) >= target,
            &scope,
            &mut tally,
        )
        .await;
    }
    let after = free(workspace);
    let freed: u64 = tally.classes.values().map(|v| v.1).sum();
    let still_low = after < low;
    crate::util::diagnostic(&format!(
        "Tico runner: disk clean-up freed {:.1} GB ({:.1} GB free now){}",
        freed as f64 / GB,
        after as f64 / GB,
        if still_low {
            "; still low: what is left is not safe for the computer to remove (docs/worktrees.md#low-disk)"
        } else {
            ""
        }
    ));
    report(&tally, before, after, low, crate::util::epoch_s())
}

/// The last step, while the volume is still short of `target` (`enough` false): finished and idle session worktrees
/// (`Sessions`), each logged and counted in the report.
async fn idle_sessions(
    sessions: &dyn Sessions,
    enough: &(dyn Fn() -> bool + Send + Sync),
    scope: &Scope,
    tally: &mut Tally,
) {
    if enough() {
        return;
    }
    for (path, bytes) in sessions.evict_idle(enough).await {
        log(&format!(
            "Tico runner: disk clean-up removed {} {} ({:.1} MB)",
            Class::IdleSession.name(),
            label(&path, scope),
            bytes as f64 / 1e6
        ));
        tally.add(Class::IdleSession, bytes);
    }
}

/// Tico's own base clones: `repos/<folder>` with a `.git` folder holding Tico's `tico-managed` marker.
pub fn base_clones(workspace: &Path) -> Vec<(String, PathBuf)> {
    let Some(repos) = real_root(workspace).and_then(|w| under(&w, "repos")) else {
        return vec![];
    };
    let Ok(entries) = std::fs::read_dir(&repos) else {
        return vec![];
    };
    let mut bases: Vec<(String, PathBuf)> = entries
        .flatten()
        .filter(|e| {
            e.file_type().is_ok_and(|t| t.is_dir())
                && !e.file_name().to_string_lossy().starts_with('.')
        })
        .filter(|e| {
            let git = e.path().join(".git");
            git.symlink_metadata().is_ok_and(|m| m.is_dir())
                && git
                    .join("tico-managed")
                    .symlink_metadata()
                    .is_ok_and(|m| m.is_file())
        })
        .map(|e| (e.file_name().to_string_lossy().into_owned(), e.path()))
        .collect();
    bases.sort();
    bases
}

/// `git worktree prune` in each base clone, one at a time, each under the lock its fetches take; a clone whose fetch
/// is running is left for the next clean-up.
async fn git_maintenance(
    workspace: &Path,
    repositories: Option<Arc<crate::repositories::Repositories>>,
    env: &Env,
    tally: &mut Tally,
) {
    let Some(repositories) = repositories else {
        return;
    };
    for (folder, base) in base_clones(workspace) {
        let Some(_sync) = repositories.try_sync_guard(&folder) else {
            continue;
        };
        let before = free(workspace);
        let _ = worktrees::git(&base, env, MAINTENANCE, false).await;
        let gained = free(workspace).saturating_sub(before);
        if gained > 0 {
            tally.add(Class::Git, gained);
            log(&format!("Tico runner: disk clean-up ran git maintenance in workspace/repos/{folder} ({:.1} MB)", gained as f64 / 1e6));
        }
    }
}

/// The reclaimed-space summary line from `docker builder prune` output, when non-zero.
fn docker_reclaimed_line(stdout: &str) -> Option<&str> {
    stdout.lines().rev().find_map(|line| {
        let trimmed = line.trim();
        let rest = trimmed
            .strip_prefix("Total reclaimed space:")
            .or_else(|| trimmed.strip_prefix("Total:"))?
            .trim();
        if rest.is_empty() || rest == "0B" {
            None
        } else {
            Some(trimmed)
        }
    })
}

/// Run a bounded, best-effort prune command; returns stdout on success, None if missing, failed or timed out.
async fn run_docker_prune(
    program: &str,
    args: &[&str],
    env: &Env,
    timeout: Duration,
) -> Option<String> {
    let mut cmd = tokio::process::Command::new(program);
    cmd.args(args)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .env_clear()
        .envs(env)
        .kill_on_drop(true);
    for key in [
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "XDG_RUNTIME_DIR",
    ] {
        if let Ok(val) = std::env::var(key) {
            cmd.env(key, val);
        }
    }
    let child = cmd.spawn().ok()?;
    let output = tokio::time::timeout(timeout, child.wait_with_output())
        .await
        .ok()?
        .ok()?;
    if !output.status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&output.stdout).into_owned())
}

/// Best-effort prune of stale (`>24h`) Docker build cache under the low mark. Never touches containers, volumes or
/// images, and never fails the clean-up if `docker` is missing, permission-denied, unavailable or times out.
async fn docker_build_cache_prune(workspace: &Path, env: &Env, tally: &mut Tally) {
    let before = free(workspace);
    let Some(stdout) = run_docker_prune("docker", DOCKER_PRUNE, env, DOCKER_PRUNE_TIMEOUT).await
    else {
        return;
    };
    let gained = free(workspace).saturating_sub(before);
    let reported = docker_reclaimed_line(&stdout);
    if gained > 0 {
        tally.add(Class::DockerBuildCache, gained);
        log(&format!(
            "Tico runner: disk clean-up pruned stale docker build cache ({:.1} MB)",
            gained as f64 / 1e6
        ));
    } else if let Some(line) = reported {
        log(&format!(
            "Tico runner: disk clean-up pruned stale docker build cache ({line})"
        ));
    }
}

/// The readiness `disk_cleanup` document (backend/models.py DiskCleanupReadiness).
pub fn report(tally: &Tally, before: u64, after: u64, low: u64, at: f64) -> Value {
    let classes: Vec<Value> = tally
        .classes
        .iter()
        .map(|(c, (n, b))| json!({"kind": c.name(), "count": n, "bytes": b}))
        .collect();
    json!({
        "at": crate::util::iso(&json!(at.floor())),
        "free_before_bytes": before,
        "free_after_bytes": after,
        "low_bytes": low,
        "freed_bytes": tally.classes.values().map(|v| v.1).sum::<u64>(),
        "classes": classes,
        "still_low": after < low,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Gone(PathBuf);
    impl Drop for Gone {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn temp(name: &str) -> (Gone, PathBuf) {
        let root = std::env::temp_dir().join(format!(
            "disk-clean-{name}-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&root).unwrap();
        let root = root.canonicalize().unwrap();
        (Gone(root.clone()), root)
    }

    fn file(path: &Path, bytes: usize) {
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, vec![b'x'; bytes]).unwrap();
    }

    fn age(path: &Path, seconds_ago: f64) {
        let at = std::time::SystemTime::now() - Duration::from_secs_f64(seconds_ago);
        let f = std::fs::File::options()
            .write(true)
            .open(path)
            .or_else(|_| std::fs::File::open(path))
            .unwrap();
        f.set_modified(at).unwrap();
    }

    /// Age a whole tree, files and folders.
    fn age_tree(path: &Path, seconds_ago: f64) {
        for entry in std::fs::read_dir(path).unwrap().flatten() {
            if entry.file_type().unwrap().is_dir() {
                age_tree(&entry.path(), seconds_ago);
            } else if entry.file_type().unwrap().is_file() {
                age(&entry.path(), seconds_ago);
            }
        }
        age(path, seconds_ago);
    }

    fn git(dir: &Path, args: &[&str]) {
        let out = std::process::Command::new("git")
            .arg("-C")
            .arg(dir)
            .args(args)
            .env_clear()
            .envs(crate::safegit::clean_environment(
                &crate::env::process_environment(),
            ))
            .env("GIT_AUTHOR_NAME", "t")
            .env("GIT_AUTHOR_EMAIL", "t@acme.example")
            .env("GIT_COMMITTER_NAME", "t")
            .env("GIT_COMMITTER_EMAIL", "t@acme.example")
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "git {args:?}: {}",
            String::from_utf8_lossy(&out.stderr)
        );
    }

    fn rows() -> Vec<Value> {
        vec![
            json!({"path": "tasks/done1/acme__app", "owner": "bot:dev", "task_id": "done1-id", "task_status": "done", "state": "present"}),
            json!({"path": "tasks/open1/acme__app", "owner": "bot:dev", "task_id": "open1-id", "task_status": "doing", "state": "present"}),
            json!({"path": "tasks/live1/acme__app", "owner": "bot:qa", "task_id": "live1-id", "task_status": "doing", "state": "present"}),
            json!({"path": "tasks/livedone/acme__app", "owner": "bot:qa", "task_id": "livedone-id", "task_status": "done", "state": "present"}),
        ]
    }

    fn scope(root: &Path) -> Scope {
        let busy = |_: &str, task: &str| task == "live1-id" || task == "livedone-id";
        std::fs::create_dir_all(root.join("ws/tasks")).unwrap();
        std::fs::create_dir_all(root.join("tmp")).unwrap();
        Scope {
            workspace: root.join("ws"),
            folders: Some(folder_states(&rows(), busy)),
            temps: vec![root.join("tmp")],
            held: Some(HashSet::new()),
            keep: vec![root.join("state-r1")],
            home: Some(root.join("home")),
            now: crate::util::epoch_s(),
            sweep: Sweep::Daily,
            assigned_dirs: None,
        }
    }

    fn forged(class: Class, path: &Path) -> Candidate {
        Candidate {
            class,
            path: path.to_path_buf(),
            bytes: 1,
            newest: 0.0,
            folder: None,
            checkout: None,
        }
    }

    /// The three allowlisted caches the home-cache tests fill, smallest first.
    fn home_caches_filled(home: &Path) -> Vec<PathBuf> {
        file(&home.join(".cache/pip/http/a/b/c1"), 4096);
        file(&home.join(".npm/_cacache/content-v2/sha512/ab/cd"), 8192);
        file(
            &home.join(".cargo/registry/cache/index.crates.io-1/serde-1.0.crate"),
            16384,
        );
        vec![
            home.join(".cache/pip"),
            home.join(".npm/_cacache"),
            home.join(".cargo/registry/cache"),
        ]
    }

    fn cargo_target(dir: &Path) {
        file(&dir.join("CACHEDIR.TAG"), 0);
        std::fs::write(
            dir.join("CACHEDIR.TAG"),
            "Signature: 8a477f597d28d172789f06886806bc55\n",
        )
        .unwrap();
        file(&dir.join("debug/big"), 4096);
    }

    fn planned(scope: &Scope) -> Vec<(Class, PathBuf)> {
        plan(scope).into_iter().map(|c| (c.class, c.path)).collect()
    }

    fn env() -> Env {
        crate::env::process_environment()
    }

    #[test]
    fn low_mark_is_fifteen_percent_or_ten_gb_capped() {
        let gb = GB as u64;
        assert_eq!(low_mark(250 * gb), 250 * gb / 100 * 15); // 15% of a 250 GB volume
        assert_eq!(low_mark(50 * gb), 10 * gb); // 10 GB beats 7.5 GB
        assert_eq!(low_mark(20 * gb), 5 * gb); // never above a quarter
        assert_eq!(low_mark(2000 * gb), 40 * gb); // nor above 40 GB
    }

    #[test]
    fn folder_states_rank_running_over_kept_over_open_over_closed() {
        let mut more = rows();
        more.push(json!({"path": "tasks/done1/acme__lib", "owner": "bot:ops", "task_id": "done1-id", "task_status": "done", "state": "present"}));
        more.push(json!({"path": "tasks/open1/acme__lib", "owner": "bot:ops", "task_id": "open1-id", "task_status": "done", "state": "present"}));
        let f = folder_states(&more, |_, task| task == "live1-id");
        assert_eq!(f["done1"].state, FolderState::Closed);
        assert_eq!(
            f["done1"].owners,
            vec![
                ("dev".to_string(), "done1-id".to_string()),
                ("ops".to_string(), "done1-id".to_string())
            ]
        );
        assert_eq!(
            f["done1"].paths,
            vec![
                "tasks/done1/acme__app".to_string(),
                "tasks/done1/acme__lib".to_string()
            ]
        );
        assert_eq!(f["open1"].state, FolderState::Open);
        assert_eq!(f["live1"].state, FolderState::Running);
        assert!(!f.contains_key("acme__app"));
    }

    #[test]
    fn a_person_owned_or_kept_tree_keeps_its_whole_folder() {
        let rows = vec![
            json!({"path": "tasks/mine/acme__app", "owner": "bot:dev", "task_id": "t", "task_status": "done", "state": "present"}),
            json!({"path": "tasks/mine/acme__web", "owner": "u_acme", "task_id": "t", "task_status": "done", "state": "present"}),
            json!({"path": "tasks/refused/acme__app", "owner": "bot:dev", "task_id": "r", "task_status": "done", "state": "present",
                   "detail_json": "{\"cleanup_requested\": true, \"error\": \"kept: ignored files\"}"}),
            json!({"path": "tasks/gaveup/acme__app", "owner": "bot:dev", "task_id": "g", "task_status": "done", "state": "present",
                   "detail_json": "{\"cleanup_gave_up\": true}"}),
        ];
        let f = folder_states(&rows, |_, _| false);
        assert_eq!(f["mine"].state, FolderState::Kept);
        assert_eq!(f["mine"].owners, vec![("dev".to_string(), "t".to_string())]);
        assert_eq!(f["refused"].state, FolderState::Kept);
        assert_eq!(f["gaveup"].state, FolderState::Kept);
        let (_g, root) = temp("kept");
        let s = Scope {
            folders: Some(f),
            ..scope(&root)
        };
        for name in ["mine", "refused", "gaveup"] {
            cargo_target(&root.join(format!("ws/tasks/{name}/acme__app/target")));
        }
        assert!(plan(&s).is_empty());
    }

    #[test]
    fn a_folder_the_server_lists_nothing_for_or_only_a_removed_link_on_an_open_task_is_left() {
        let (_g, root) = temp("unlisted");
        let tasks = root.join("ws/tasks");
        let rows = vec![
            json!({"path": "tasks/reopened/acme__app", "owner": "bot:dev", "task_id": "x", "task_status": "doing", "state": "removed"}),
        ];
        let s = Scope {
            folders: Some(folder_states(&rows, |_, _| false)),
            ..scope(&root)
        };
        cargo_target(&tasks.join("reopened/acme__app/target"));
        file(&tasks.join("orphan/node_modules/a.js"), 10);
        age_tree(&tasks.join("orphan"), 30.0 * 86400.0);
        assert!(plan(&s).is_empty());
        // A retired computer's empty inventory deletes nothing.
        let empty = Scope {
            folders: Some(folder_states(&[], |_, _| false)),
            ..s.clone()
        };
        cargo_target(&tasks.join("done1/acme__app/target"));
        assert!(plan(&empty).is_empty());
    }

    #[test]
    fn finished_task_caches_go_and_open_tasks_and_running_turns_folders_stay() {
        let (_g, root) = temp("tasks");
        let s = scope(&root);
        let tasks = root.join("ws/tasks");
        // A done task's folder: its build output, node_modules and a venv beside the tree go.
        cargo_target(&tasks.join("done1/acme__app/target"));
        file(&tasks.join("done1/acme__app/node_modules/x/index.js"), 100);
        file(&tasks.join("done1/acme__app/src/main.rs"), 10);
        file(&tasks.join("done1/venv/pyvenv.cfg"), 10);
        // An open idle task's caches stay: its next turn needs them.
        cargo_target(&tasks.join("open1/acme__app/target"));
        // A running turn's folder, even of a done task, is never touched.
        cargo_target(&tasks.join("live1/acme__app/target"));
        cargo_target(&tasks.join("livedone/acme__app/target"));
        let got = planned(&s);
        let paths: Vec<&PathBuf> = got.iter().map(|(_, p)| p).collect();
        assert!(got.iter().all(|(c, _)| *c == Class::FinishedTaskCache));
        assert_eq!(paths.len(), 3);
        for p in [
            "done1/acme__app/target",
            "done1/acme__app/node_modules",
            "done1/venv",
        ] {
            assert!(paths.contains(&&tasks.join(p)), "{p}");
        }
        for c in plan(&s) {
            remove(&c, &s);
        }
        assert!(
            !tasks.join("done1/acme__app/target").exists()
                && !tasks.join("done1/acme__app/node_modules").exists()
        );
        assert!(tasks.join("done1/acme__app/src/main.rs").exists());
        assert!(tasks.join("open1/acme__app/target/debug/big").exists());
        assert!(tasks.join("live1/acme__app/target/debug/big").exists());
        // Without the server's rows no task folder is touched.
        cargo_target(&tasks.join("done1/acme__app/target"));
        let blind = Scope {
            folders: None,
            ..s.clone()
        };
        assert!(plan(&blind).iter().all(|c| !c.path.starts_with(&tasks)));
    }

    #[test]
    fn a_subtask_turn_running_in_its_parents_lane_keeps_the_subtasks_folder() {
        let (_g, root) = temp("subtask");
        let rows = vec![
            json!({"path": "tasks/t2short/acme__app", "owner": "bot:dev", "task_id": "t2", "task_status": "done", "state": "present"}),
        ];
        // The turn is recorded under its lane's task t1 but claims t2 (sessions.rs LiveTurn).
        let turn = crate::sessions::LiveTurn::of(
            &json!({"bot": "bot:dev", "lane": "task:t1", "task": {"id": "t2"}}),
        );
        let folders = folder_states(&rows, |bot, task| turn.bot == bot && turn.on(task));
        assert_eq!(folders["t2short"].state, FolderState::Running);
        let s = Scope {
            folders: Some(folders),
            ..scope(&root)
        };
        cargo_target(&root.join("ws/tasks/t2short/acme__app/target"));
        assert!(plan(&s).is_empty());
    }

    /// A clean checkout of `origin` at `tree` with everything pushed and `node_modules/` and `target/` ignored.
    fn pushed_checkout(root: &Path, tree: &Path) {
        let origin = root.join("origin.git");
        std::fs::create_dir_all(&origin).unwrap();
        git(&origin, &["init", "-q", "--bare", "-b", "main"]);
        std::fs::create_dir_all(tree).unwrap();
        git(tree, &["init", "-q", "-b", "main"]);
        git(
            tree,
            &["remote", "add", "origin", &origin.display().to_string()],
        );
        std::fs::write(tree.join(".gitignore"), "node_modules/\ntarget/\n").unwrap();
        git(tree, &["add", ".gitignore"]);
        git(tree, &["commit", "-q", "-m", "first"]);
        git(tree, &["push", "-q", "origin", "main"]);
    }

    #[tokio::test]
    async fn an_ignored_cache_in_a_clean_pushed_checkout_goes_and_one_git_tracks_stays() {
        let (_g, root) = temp("tracked");
        let s = scope(&root);
        let tree = root.join("ws/tasks/done1/acme__app");
        pushed_checkout(&root, &tree);
        cargo_target(&tree.join("target"));
        // A committed node_modules (vendored dependencies) is source, not a cache.
        file(&tree.join("node_modules/vendored/index.js"), 50);
        git(&tree, &["add", "-f", "node_modules/vendored/index.js"]);
        git(&tree, &["commit", "-q", "-m", "vendor"]);
        git(&tree, &["push", "-q", "origin", "main"]);
        let got = plan(&s);
        let by = |p: &str| {
            got.iter()
                .find(|c| c.path == tree.join(p))
                .cloned()
                .unwrap()
        };
        assert_eq!(by("target").checkout.as_deref(), Some(tree.as_path()));
        assert!(git_clear(&by("target"), &env()).await);
        assert!(!git_clear(&by("node_modules"), &env()).await);
    }

    #[tokio::test]
    async fn a_checkout_holding_unsaved_work_keeps_even_its_caches() {
        let (_g, root) = temp("unsaved");
        let s = scope(&root);
        let tree = root.join("ws/tasks/done1/acme__app");
        pushed_checkout(&root, &tree);
        cargo_target(&tree.join("target"));
        let target = || {
            plan(&s)
                .into_iter()
                .find(|c| c.path == tree.join("target"))
                .unwrap()
        };
        assert!(git_clear(&target(), &env()).await);
        // Uncommitted work.
        file(&tree.join("notes.txt"), 5);
        assert!(!git_clear(&target(), &env()).await);
        // Committed but not pushed.
        git(&tree, &["add", "notes.txt"]);
        git(&tree, &["commit", "-q", "-m", "unpushed work"]);
        assert!(!git_clear(&target(), &env()).await);
        git(&tree, &["push", "-q", "origin", "main"]);
        assert!(git_clear(&target(), &env()).await);
        // An ignored file outside build folders (a local .env).
        std::fs::write(tree.join(".gitignore"), "node_modules/\ntarget/\n.env\n").unwrap();
        git(&tree, &["commit", "-q", "-am", "ignore env"]);
        git(&tree, &["push", "-q", "origin", "main"]);
        file(&tree.join(".env"), 5);
        assert!(!git_clear(&target(), &env()).await);
        // A file under the cache git would show (not ignored there).
        std::fs::remove_file(tree.join(".env")).unwrap();
        std::fs::write(tree.join(".gitignore"), "node_modules/\ntarget/debug/\n").unwrap();
        git(&tree, &["commit", "-q", "-am", "narrow"]);
        git(&tree, &["push", "-q", "origin", "main"]);
        assert!(!git_clear(&target(), &env()).await);
        assert!(tree.join("target/debug/big").exists() && tree.join(".git").is_dir());
    }

    #[test]
    fn symlinks_out_of_the_workspace_are_never_followed_or_removed() {
        let (_g, root) = temp("links");
        let (_o, outside) = temp("outside");
        let s = scope(&root);
        let tasks = root.join("ws/tasks");
        cargo_target(&outside.join("target"));
        file(&outside.join("node_modules/keep.js"), 10);
        std::fs::create_dir_all(tasks.join("done1/acme__app")).unwrap();
        // A cache folder that is a symlink, a task folder that is a symlink, and a link inside a cache.
        std::os::unix::fs::symlink(
            outside.join("node_modules"),
            tasks.join("done1/acme__app/node_modules"),
        )
        .unwrap();
        std::os::unix::fs::symlink(&outside, tasks.join("open1")).unwrap();
        file(&tasks.join("done1/acme__app/target/CACHEDIR.TAG"), 0);
        std::fs::write(
            tasks.join("done1/acme__app/target/CACHEDIR.TAG"),
            "Signature: 8a477f597d28d172789f06886806bc55\n",
        )
        .unwrap();
        std::os::unix::fs::symlink(
            outside.join("target"),
            tasks.join("done1/acme__app/target/out"),
        )
        .unwrap();
        // A tmp entry reached through a symlink.
        std::os::unix::fs::symlink(&outside, root.join("tmp/old-link")).unwrap();
        let got = plan(&s);
        assert_eq!(
            got.iter().map(|c| c.path.clone()).collect::<Vec<_>>(),
            vec![tasks.join("done1/acme__app/target")]
        );
        for c in &got {
            remove(c, &s);
        }
        assert!(
            outside.join("target/debug/big").exists()
                && outside.join("node_modules/keep.js").exists()
        );
        // A planned folder swapped for a symlink before removal is refused.
        cargo_target(&tasks.join("done1/acme__app/target"));
        let c = plan(&s)
            .into_iter()
            .find(|c| c.class == Class::FinishedTaskCache)
            .unwrap();
        std::fs::remove_dir_all(&c.path).unwrap();
        std::os::unix::fs::symlink(outside.join("target"), &c.path).unwrap();
        assert_eq!(remove(&c, &s), 0);
        assert!(outside.join("target/debug/big").exists());
    }

    #[test]
    fn nothing_on_another_volume_or_under_a_mount_point_is_planned_or_removed() {
        let (_g, root) = temp("volumes");
        let s = scope(&root);
        let dev = device(&root.join("ws")).unwrap();
        // A walk marks anything on another volume and does not enter it.
        let other = walk(&root.join("tmp"), dev + 1, None);
        assert!(other.mount && other.bytes == 0);
        // A temp root on another volume (tmpfs /dev/shm, when the test folder is elsewhere) is never planned.
        let shm = Path::new("/dev/shm");
        if device(shm).is_some_and(|d| d != dev) && shm.is_dir() {
            let away = shm.join(format!("disk-clean-{}", uuid::Uuid::new_v4().simple()));
            let _a = Gone(away.clone());
            file(&away.join("old/x.bin"), 100);
            age_tree(&away, 3.0 * 86400.0);
            let s2 = Scope {
                temps: vec![away.clone()],
                ..s.clone()
            };
            assert!(plan(&s2).is_empty());
            let c = Candidate {
                class: Class::Tmp,
                path: away.join("old"),
                bytes: 100,
                newest: 0.0,
                folder: None,
                checkout: None,
            };
            assert_eq!(remove(&c, &s2), 0);
            assert!(away.join("old/x.bin").exists());
        }
        // The workspace's own entries count only blocks no other hard link keeps.
        file(&root.join("tmp/linked/a.bin"), 8192);
        std::fs::hard_link(root.join("tmp/linked/a.bin"), root.join("ws/a-link.bin")).unwrap();
        assert_eq!(walk(&root.join("tmp/linked"), dev, None).bytes, 0);
    }

    #[test]
    fn old_unheld_temp_entries_and_scratch_clones_go_and_live_and_fresh_ones_stay() {
        let (_g, root) = temp("tmp");
        let mut s = scope(&root);
        let tmp = root.join("tmp");
        file(&tmp.join("old-build/out.bin"), 1000);
        age_tree(&tmp.join("old-build"), 2.0 * 86400.0);
        file(&tmp.join("fresh/out.bin"), 1000);
        file(&tmp.join("held-old/log.txt"), 1000);
        age_tree(&tmp.join("held-old"), 2.0 * 86400.0);
        file(&tmp.join("tico-trust-1/x.gitconfig"), 10);
        age_tree(&tmp.join("tico-trust-1"), 2.0 * 86400.0);
        file(&tmp.join("old-file.log"), 10);
        age(&tmp.join("old-file.log"), 2.0 * 86400.0);
        // A scratch clone a bot made in the temp folder, at the top or one level down, untouched for days.
        file(&tmp.join("clone/.git/HEAD"), 10);
        age_tree(&tmp.join("clone"), 2.0 * 86400.0);
        file(&tmp.join("work/repo/.git"), 10);
        age_tree(&tmp.join("work"), 2.0 * 86400.0);
        s.held = Some(HashSet::from([tmp.join("held-old/log.txt")]));
        let got = planned(&s);
        assert!(got.iter().all(|(c, _)| *c == Class::Tmp));
        let paths: Vec<&PathBuf> = got.iter().map(|(_, p)| p).collect();
        assert_eq!(paths.len(), 4, "{paths:?}");
        for want in ["old-build", "old-file.log", "clone", "work"] {
            assert!(paths.contains(&&tmp.join(want)), "{want}");
        }
        let freed: u64 = plan(&s).iter().map(|c| remove(c, &s)).sum();
        assert!(freed >= 1000);
        assert!(
            !tmp.join("old-build").exists()
                && tmp.join("fresh/out.bin").exists()
                && tmp.join("held-old/log.txt").exists()
        );
        assert!(
            tmp.join("tico-trust-1/x.gitconfig").exists()
                && !tmp.join("clone").exists()
                && !tmp.join("work").exists()
        );
        // Where open files cannot be read, the temp folder is left.
        file(&tmp.join("old2/x"), 10);
        age_tree(&tmp.join("old2"), 2.0 * 86400.0);
        let blind = Scope {
            held: None,
            ..s.clone()
        };
        assert!(plan(&blind).is_empty());
    }

    #[test]
    fn the_runners_state_is_never_a_candidate() {
        let (_g, root) = temp("keep");
        let mut s = scope(&root);
        let state = root.join("tmp/runner-state");
        file(&state.join("heartbeat"), 10);
        age_tree(&state, 2.0 * 86400.0);
        s.keep = vec![state.clone()];
        assert!(plan(&s)
            .iter()
            .all(|c| !c.path.starts_with(&state) && !state.starts_with(&c.path)));
    }

    #[test]
    fn a_turn_that_starts_after_the_folder_was_locked_stops_its_removal() {
        let (_g, root) = temp("late");
        let client = Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
        let lanes = crate::sessions::Lanes::new(Arc::new(crate::repositories::Repositories::new(
            &root, &root, client,
        )));
        let owners = vec![("dev".to_string(), "t2".to_string())];
        assert!(owners_free(&owners, &lanes));
        // A claim that was on its way registers its turn on the subtask, in its parent's lane.
        lanes.attempts.lock().unwrap().insert(
            "a1".into(),
            crate::sessions::LiveTurn::of(
                &json!({"bot": "bot:dev", "lane": "task:t1", "task": {"id": "t2"}}),
            ),
        );
        assert!(!owners_free(&owners, &lanes));
        // So does another bot's turn on the task (a reviewer's).
        lanes.attempts.lock().unwrap().clear();
        lanes.attempts.lock().unwrap().insert(
            "a2".into(),
            crate::sessions::LiveTurn::of(
                &json!({"bot": "bot:qa", "lane": "task:t2", "task": {"id": "t2"}}),
            ),
        );
        assert!(!owners_free(&owners, &lanes));
    }

    #[tokio::test]
    async fn a_hub_cli_step_on_any_link_in_the_folder_keeps_it() {
        let (_g, root) = temp("tasklock");
        let ws = root.join("ws");
        std::fs::create_dir_all(ws.join("tasks")).unwrap();
        let paths = vec![
            "tasks/done1/acme__app".to_string(),
            "tasks/done1/acme__lib".to_string(),
        ];
        let step = worktrees::locked(&ws, &paths[1]).await.unwrap();
        assert!(worktrees::try_locked(&ws, &paths).is_none());
        drop(step);
        let held = worktrees::try_locked(&ws, &paths).unwrap();
        assert!(!held.is_empty());
        // Two paths sharing a lock file take it once, so the clean-up never waits on itself.
        let same: Vec<String> = vec![paths[0].clone(), paths[0].clone()];
        drop(held);
        assert_eq!(worktrees::try_locked(&ws, &same).unwrap().len(), 1);
    }

    #[test]
    fn git_maintenance_only_prunes_and_only_in_tico_base_clones() {
        assert_eq!(MAINTENANCE, &["worktree", "prune"]);
        assert!(!MAINTENANCE.contains(&"gc") && !MAINTENANCE.contains(&"repack"));
        let (_g, root) = temp("bases");
        let repos = root.join("ws/repos");
        file(&repos.join("acme__app/.git/tico-managed"), 0);
        file(&repos.join("acme__bot/.git/HEAD"), 0); // a bot's own repository: no marker
        file(&repos.join("nested/acme__x/.git/tico-managed"), 0);
        std::os::unix::fs::symlink(repos.join("acme__app"), repos.join("acme__link")).unwrap();
        let got: Vec<String> = base_clones(&root.join("ws"))
            .into_iter()
            .map(|b| b.0)
            .collect();
        assert_eq!(got, vec!["acme__app".to_string()]);
    }

    #[tokio::test]
    async fn a_base_clone_whose_fetch_holds_its_lock_is_left() {
        let (_g, root) = temp("synclock");
        let client = Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
        let repos = Arc::new(crate::repositories::Repositories::new(
            &root.join("ws"),
            &root.join("state"),
            client,
        ));
        let fetch = repos.try_sync_guard("acme__app").unwrap();
        assert!(repos.try_sync_guard("acme__app").is_none());
        drop(fetch);
        assert!(repos.try_sync_guard("acme__app").is_some());
    }

    #[test]
    fn a_low_disk_retries_only_finished_worktrees_the_server_asked_to_clean() {
        let asked = "{\"cleanup_requested\": true}";
        let row = |id: &str, status: &str, state: &str, detail: &str| {
            json!({"id": id, "path": format!("tasks/{id}/acme__app"), "task_id": id, "owner": "bot:dev", "repo": "acme/app",
                   "branch": "tico/x", "task_status": status, "state": state, "detail_json": detail})
        };
        let rows = vec![
            row("done", "done", "present", asked),
            row("declined", "declined", "present", asked),
            row("open", "doing", "present", asked),
            row(
                "gave-up",
                "done",
                "present",
                "{\"cleanup_requested\": true, \"cleanup_gave_up\": true}",
            ),
            row("gone", "done", "removed", asked),
            row("not-asked", "done", "present", "{}"),
            row("queued", "done", "present", asked),
        ];
        let got =
            worktrees::urgent_removals(&rows, &[json!({"link_id": "queued", "action": "remove"})]);
        let ids: Vec<String> = got.iter().map(|a| text_of(&a["link_id"])).collect();
        assert_eq!(ids, vec!["done", "declined"]);
        assert_eq!(got[0]["action"], "remove");
        assert_eq!(got[0]["path"], "tasks/done/acme__app");
        assert_eq!(got[0]["owner"], "bot:dev");
    }

    struct Evicts(Vec<(PathBuf, u64)>, std::sync::atomic::AtomicUsize);
    impl Sessions for Evicts {
        fn evict_idle<'a>(
            &'a self,
            enough: &'a (dyn Fn() -> bool + Send + Sync),
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Vec<(PathBuf, u64)>> + Send + 'a>>
        {
            self.1.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            let mut out = vec![];
            for e in &self.0 {
                if enough() {
                    break;
                }
                out.push(e.clone());
            }
            Box::pin(async move { out })
        }
    }

    #[tokio::test]
    async fn a_disk_still_low_takes_idle_session_worktrees_and_says_so_in_the_report() {
        let (_g, root) = temp("idle");
        let scope = Scope {
            workspace: root.clone(),
            ..Default::default()
        };
        let a = root.join("sessions/bot-qa/t1");
        let b = root.join("sessions/bot-qa/t2");
        let sessions = Evicts(
            vec![(a, 1_750_000_000), (b, 1_750_000_000)],
            Default::default(),
        );
        let mut tally = Tally::default();
        // Enough free after the first one: the second stays.
        let taken = std::sync::atomic::AtomicUsize::new(0);
        let enough = || taken.fetch_add(1, std::sync::atomic::Ordering::SeqCst) >= 2;
        idle_sessions(&sessions, &enough, &scope, &mut tally).await;
        let r = report(&tally, 1, 2, 30, 0.0);
        assert_eq!(
            r["classes"],
            json!([{"kind": "idle_session_worktree", "count": 1, "bytes": 1_750_000_000u64}])
        );
        assert_eq!(r["freed_bytes"], 1_750_000_000u64);
        // A disk already back above the mark asks for none.
        let none = Evicts(vec![(root.join("x"), 1)], Default::default());
        let mut untouched = Tally::default();
        idle_sessions(&none, &|| true, &scope, &mut untouched).await;
        assert!(untouched.classes.is_empty());
        assert_eq!(none.1.load(std::sync::atomic::Ordering::SeqCst), 0);
    }

    #[test]
    fn a_size_counts_only_the_workspace_volume_and_never_follows_a_link() {
        let (_g, root) = temp("size");
        file(&root.join("ws/sessions/bot-qa/t1/big.bin"), 8192);
        std::os::unix::fs::symlink(root.join("ws/sessions/bot-qa/t1"), root.join("ws/link"))
            .unwrap();
        assert!(size_on(&root.join("ws/sessions/bot-qa/t1"), &root.join("ws")) >= 8192);
        assert_eq!(size_on(&root.join("ws/link"), &root.join("ws")), 0);
        assert_eq!(size_on(&root.join("ws/missing"), &root.join("ws")), 0);
        // A live pipe inside (as a mount point would be) keeps the whole tree.
        let pipe = std::ffi::CString::new(
            root.join("ws/sessions/bot-qa/t1/node_modules.sock")
                .to_str()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(unsafe { libc::mkfifo(pipe.as_ptr(), 0o600) }, 0);
        assert_eq!(
            size_on(&root.join("ws/sessions/bot-qa/t1"), &root.join("ws")),
            0
        );
    }

    #[test]
    fn a_size_keeps_a_tree_under_a_mount_point_of_the_same_volume_or_with_a_folder_it_cannot_read()
    {
        let (_g, root) = temp("bind");
        let tree = root.join("ws/sessions/bot-qa/t1");
        file(&tree.join("target/big.bin"), 8192);
        let ws = root.join("ws");
        let real = tree.canonicalize().unwrap();
        let line =
            |at: &str| format!("36 29 8:1 /src {at} rw,relatime shared:1 - ext4 /dev/sda1 rw\n");
        // Elsewhere in the table, a sibling folder whose name starts the same included: counted.
        let elsewhere = line("/") + &line(&format!("{}0/target", real.display()));
        assert!(size_with_mounts(&tree, &ws, Some(&elsewhere)) >= 8192);
        // A bind mount at a build folder in it, on the same volume so the device check cannot see it: kept.
        let bound = line(&format!("{}/target", real.display()));
        assert_eq!(size_with_mounts(&tree, &ws, Some(&bound)), 0);
        // The table escapes a space in a path: a worktree whose name has one is still matched.
        let spaced = root.join("ws/sessions/bot-qa/t 2");
        file(&spaced.join("target/big.bin"), 8192);
        let escaped = spaced
            .canonicalize()
            .unwrap()
            .display()
            .to_string()
            .replace(' ', "\\040");
        assert_eq!(
            size_with_mounts(&spaced, &ws, Some(&line(&format!("{escaped}/target")))),
            0
        );
        // A mount table that cannot be read keeps everything.
        assert_eq!(size_with_mounts(&tree, &ws, None), 0);
        // A folder it cannot open (unless this user reads everything anyway).
        let locked = tree.join("locked");
        std::fs::create_dir_all(&locked).unwrap();
        std::fs::set_permissions(&locked, std::os::unix::fs::PermissionsExt::from_mode(0o000))
            .unwrap();
        let readable = std::fs::read_dir(&locked).is_ok();
        let size = size_with_mounts(&tree, &ws, Some(""));
        std::fs::set_permissions(&locked, std::os::unix::fs::PermissionsExt::from_mode(0o700))
            .unwrap();
        if readable {
            assert!(size >= 8192);
        } else {
            assert_eq!(size, 0);
        }
    }

    #[test]
    fn home_caches_on_the_allowlist_go_when_unheld_and_stay_when_held() {
        let (_g, root) = temp("home");
        let mut s = scope(&root);
        let home = root.join("home");
        let caches = home_caches_filled(&home);
        // Beside them, what is not on the allowlist: Cargo's own tools and sign-in, Playwright's browsers, another cache.
        for keep in [
            ".cargo/bin/cargo-tool",
            ".cargo/config.toml",
            ".cache/ms-playwright/chromium-1/chrome",
            ".cache/other-tool/blob",
            ".docker/buildx/blob",
        ] {
            file(&home.join(keep), 4096);
        }
        // Largest first, and nothing but the allowlist.
        let got = planned(&s);
        let homes: Vec<_> = got.iter().filter(|c| c.0 == Class::HomeCache).collect();
        assert_eq!(
            homes.iter().map(|c| c.1.clone()).collect::<Vec<_>>(),
            caches.iter().rev().cloned().collect::<Vec<_>>()
        );
        assert!(got
            .iter()
            .all(|(_, p)| !p.starts_with(&home) || caches.contains(p)));
        // One a process holds anything under is not planned, and one held after it was planned is not removed.
        s.held = Some(HashSet::from([caches[0].join("http/a/b/c1")]));
        assert!(plan(&s).iter().all(|c| c.path != caches[0]));
        let late = plan(&s).into_iter().find(|c| c.path == caches[1]).unwrap();
        s.held = Some(HashSet::from([caches[1].join("content-v2")]));
        assert_eq!(remove(&late, &s), 0);
        assert!(caches[1].join("content-v2/sha512/ab/cd").exists());
        // Where held paths cannot be read (not Linux), no home cache is planned or removed.
        s.held = None;
        assert!(plan(&s).iter().all(|c| c.class != Class::HomeCache));
        assert_eq!(remove(&forged(Class::HomeCache, &caches[2]), &s), 0);
        // Unheld: each goes, and only it.
        s.held = Some(HashSet::new());
        for c in plan(&s).into_iter().filter(|c| c.class == Class::HomeCache) {
            assert!(remove(&c, &s) > 0, "{}", c.path.display());
        }
        assert!(caches.iter().all(|c| !c.exists()));
        for kept in [
            ".cargo/bin/cargo-tool",
            ".cargo/config.toml",
            ".cache/ms-playwright/chromium-1/chrome",
            ".cache/other-tool/blob",
            ".docker/buildx/blob",
        ] {
            assert!(home.join(kept).exists(), "{kept}");
        }
        // A home cache reached through a symlink, or a home folder that is one, is never planned.
        let (_o, outside) = temp("outside-cache");
        file(&outside.join("pip/http/x"), 4096);
        std::fs::create_dir_all(home.join(".cache")).unwrap();
        std::os::unix::fs::symlink(outside.join("pip"), home.join(".cache/pip")).unwrap();
        assert!(plan(&s).iter().all(|c| c.class != Class::HomeCache));
        assert_eq!(
            remove(&forged(Class::HomeCache, &home.join(".cache/pip")), &s),
            0
        );
        std::os::unix::fs::symlink(&outside, root.join("linked-home")).unwrap();
        s.home = Some(root.join("linked-home"));
        assert!(plan(&s).iter().all(|c| c.class != Class::HomeCache));
        assert!(outside.join("pip/http/x").exists());
    }

    #[test]
    fn the_daily_sweep_fires_once_a_day_between_the_low_mark_and_35_percent() {
        let gb = GB as u64;
        let total = 100 * gb;
        let (low, mark) = (low_mark(total), sweep_mark(total));
        assert_eq!((low, mark), (15 * gb, 35 * gb));
        let d = DiskClean::new();
        let t0 = Instant::now();
        // Above 35% free: nothing, and no day is taken.
        assert_eq!(d.due(total, 50 * gb, t0), None);
        assert_eq!(d.due(total, 20 * gb, t0), Some(Sweep::Daily));
        for later in [60, 3600, 23 * 3600] {
            assert_eq!(d.due(total, 20 * gb, t0 + Duration::from_secs(later)), None);
        }
        let next_day = t0 + SWEEP_EVERY + Duration::from_secs(1);
        assert_eq!(d.due(total, 20 * gb, next_day), Some(Sweep::Daily));
        // Below the low mark the full clean-up keeps its own 30 minutes, whatever the sweep did.
        assert_eq!(d.due(total, 10 * gb, t0), Some(Sweep::Low));
        assert_eq!(d.due(total, 10 * gb, t0 + Duration::from_secs(60)), None);
        assert_eq!(
            d.due(total, 10 * gb, t0 + CLEAN_EVERY + Duration::from_secs(1)),
            Some(Sweep::Low)
        );
        assert_eq!(
            d.due(total, 20 * gb, next_day + Duration::from_secs(60)),
            None
        );
    }

    #[test]
    fn the_daily_sweep_takes_old_temp_entries_and_home_caches_alone() {
        let (_g, root) = temp("sweep");
        let s = scope(&root);
        let home = root.join("home");
        let caches = home_caches_filled(&home);
        // What a full clean-up would take: a finished task's cache and an old temp entry.
        let finished = root.join("ws/tasks/done1/acme__app/target");
        cargo_target(&finished);
        let old = root.join("tmp/old-build");
        file(&old.join("big"), 4096);
        age_tree(&old, 2.0 * 86400.0);
        assert!(planned(&s)
            .iter()
            .any(|(c, _)| *c == Class::FinishedTaskCache));
        assert!(planned(&s).iter().any(|(c, _)| *c == Class::Tmp));
        let sweep = sweep_scope(
            &s.workspace,
            s.keep.clone(),
            s.temps.clone(),
            s.home.clone(),
            Some(HashSet::new()),
        );
        assert!(plan(&sweep)
            .iter()
            .all(|c| matches!(c.class, Class::Tmp | Class::HomeCache)));
        let unheld = || Some(HashSet::new());
        // Enough free already: nothing goes.
        assert!(clean_sweep(&sweep, &|| true, &unheld, &|| None)
            .classes
            .is_empty());
        assert!(caches.iter().all(|c| c.exists()) && old.exists());
        // What processes hold is read again before each removal: unreadable then, nothing goes; a cache a build
        // opened after planning stays while the others go.
        assert!(clean_sweep(&sweep, &|| false, &|| None, &|| None)
            .classes
            .is_empty());
        assert!(caches.iter().all(|c| c.exists()) && old.exists());
        let opened = caches[2].join("index.crates.io-1/serde-1.0.crate");
        let late = clean_sweep(
            &sweep,
            &|| false,
            &|| Some(HashSet::from([opened.clone()])),
            &|| None,
        );
        assert_eq!(late.classes[&Class::HomeCache].0, 2);
        assert_eq!(late.classes[&Class::Tmp].0, 1);
        assert!(opened.exists() && !caches[0].exists() && !caches[1].exists() && !old.exists());
        home_caches_filled(&home);
        let tally = clean_sweep(&sweep, &|| false, &unheld, &|| None);
        assert_eq!(
            tally.classes.keys().collect::<Vec<_>>(),
            vec![&Class::HomeCache]
        );
        assert_eq!(tally.classes[&Class::HomeCache].0, 3);
        assert_eq!(
            report(&tally, 1, 2, 3, 0.0)["classes"][0]["kind"],
            "home_cache"
        );
        assert!(caches.iter().all(|c| !c.exists()));
        assert!(finished.join("debug/big").exists());
    }

    /// A bot's scratch clone in the temp folder, as `qa43720/repo` was: a `.git` and source files named for tokens.
    fn scratch_clone(entry: &Path) {
        file(&entry.join("repo/.git/HEAD"), 10);
        file(&entry.join("repo/.git/objects/pack/pack-1.pack"), 4096);
        file(&entry.join("repo/src/token.ts"), 4096);
        file(&entry.join("repo/src/lib/tokenize.test.ts"), 10);
        file(&entry.join("repo/node_modules/jose/dist/jwk/token.js"), 10);
        age_tree(entry, 2.0 * 86400.0);
    }

    #[test]
    fn an_old_scratch_clone_in_the_temp_folder_goes_at_the_low_mark_and_in_the_daily_sweep() {
        let (_g, root) = temp("scratch");
        let s = scope(&root);
        let clone = root.join("tmp/qa43720");
        scratch_clone(&clone);
        let c = plan(&s).into_iter().find(|c| c.path == clone);
        assert!(c.as_ref().is_some_and(|c| c.class == Class::Tmp));
        assert!(remove(&c.unwrap(), &s) >= 4096);
        assert!(!clone.exists());
        scratch_clone(&clone);
        let sweep = sweep_scope(
            &s.workspace,
            s.keep.clone(),
            s.temps.clone(),
            s.home.clone(),
            Some(HashSet::new()),
        );
        let tally = clean_sweep(&sweep, &|| false, &|| Some(HashSet::new()), &|| None);
        assert_eq!(tally.classes[&Class::Tmp].0, 1);
        assert!(!clone.exists());
    }

    fn tico_scratch_clone(entry: &Path) {
        scratch_clone(entry);
        for rel in [
            "backend/credentials.py",
            "backend/__pycache__/credentials.cpython-315.pyc",
            "baselines/ruff/backend/credentials.py.json",
            "docs/credentials.md",
            "src/credentials.ts",
            "src/credentials.rs",
            "src/credentials/mod.rs",
        ] {
            file(&entry.join("repo").join(rel), 4096);
        }
        age_tree(entry, 5.0 * 3600.0);
    }

    #[test]
    fn low_disk_removes_old_tico_checkouts_with_credential_source() {
        let (_g, root) = temp("tico-checkouts");
        let s = Scope {
            sweep: Sweep::Low,
            ..scope(&root)
        };
        let clones = ["tico-qa-1.abc", "qa-1.abc"].map(|name| root.join("tmp").join(name));
        for clone in &clones {
            tico_scratch_clone(clone);
        }
        let tally = clean_sweep(&s, &|| false, &|| Some(HashSet::new()), &|| None);
        assert_eq!(tally.classes[&Class::Tmp].0, 2);
        assert!(clones.iter().all(|p| !p.exists()));
    }

    fn assert_tico_scratch_sign_in_stays(rel: &str) {
        let (_g, root) = temp("tico-sign-in");
        let s = Scope {
            sweep: Sweep::Low,
            ..scope(&root)
        };
        let entry = root.join("tmp/tico-qa-1.abc");
        tico_scratch_clone(&entry);
        let planned = plan(&s).into_iter().find(|c| c.path == entry).unwrap();
        let credential = entry.join("repo").join(rel);
        file(&credential, 4096);
        age_tree(&entry, 5.0 * 3600.0);
        assert!(plan(&s).iter().all(|c| c.path != entry));
        assert_eq!(remove(&planned, &s), 0);
        assert!(credential.exists() && entry.join("repo/backend/credentials.py").exists());
    }

    #[test]
    fn an_untracked_credentials_json_keeps_a_tico_checkout() {
        assert_tico_scratch_sign_in_stays("backend/credentials.json");
    }

    #[test]
    fn a_bare_credentials_file_keeps_a_tico_checkout() {
        assert_tico_scratch_sign_in_stays("backend/credentials");
    }

    #[test]
    fn a_dot_credentials_json_keeps_a_tico_checkout() {
        assert_tico_scratch_sign_in_stays("backend/.credentials.json");
    }

    #[test]
    fn an_auth_json_keeps_a_tico_checkout() {
        assert_tico_scratch_sign_in_stays("src/credentials/auth.json");
    }

    #[test]
    fn untracked_key_or_other_data_inside_source_credentials_keeps_the_checkout() {
        for rel in [
            "src/credentials/local/server.key",
            "src/credentials/api-token.txt",
            "src/credentials/settings.json",
        ] {
            assert_tico_scratch_sign_in_stays(rel);
        }
    }

    #[test]
    fn package_shaped_directories_do_not_exempt_auth_json() {
        assert_tico_scratch_sign_in_stays("lib/site-packages/saved/auth.json");
        assert_tico_scratch_sign_in_stays("node_modules/saved/auth.json");
    }

    #[test]
    fn an_auth_file_missing_from_the_wheel_record_keeps_the_environment() {
        let (_g, root) = temp("temp-wheel-added-auth");
        let s = scope(&root);
        let entry = root.join("tmp/old-venv");
        let site = entry.join("lib/python3.15/site-packages");
        file(&site.join("pkg/tokens.py"), 4096);
        wheel_record(&site, "pkg", "pkg/tokens.py,,\n");
        age_tree(&entry, 2.0 * TMP_AGE);
        let candidate = plan(&s).into_iter().find(|c| c.path == entry).unwrap();
        let credential = site.join("pkg/auth.json");
        file(&credential, 4096);
        age_tree(&entry, 2.0 * TMP_AGE);
        assert!(plan(&s).iter().all(|c| c.path != entry));
        assert_eq!(remove(&candidate, &s), 0);
        assert!(credential.exists());
    }

    fn npm_manifest(package: &Path, name: &str) {
        let manifest = package.join("package.json");
        file(&manifest, 0);
        std::fs::write(
            manifest,
            json!({"name": name, "version": "1.0.0"}).to_string(),
        )
        .unwrap();
    }

    fn wheel_record(site: &Path, dist: &str, paths: &str) {
        let record = site.join(format!("{dist}-1.0.dist-info/RECORD"));
        file(&record, 0);
        std::fs::write(record, paths).unwrap();
    }

    #[test]
    fn old_runner_temp_names_are_kept() {
        let (_g, root) = temp("runner-temp-names");
        let s = scope(&root);
        for prefix in crate::temp_names::PROTECTED {
            let path = root.join("tmp").join(format!("{prefix}old"));
            file(&path, 4096);
            age(&path, 2.0 * TMP_AGE);
            assert!(plan(&s).iter().all(|c| c.path != path), "{prefix}");
            assert_eq!(remove(&forged(Class::Tmp, &path), &s), 0, "{prefix}");
            assert!(path.exists(), "{prefix}");
        }
    }

    #[test]
    fn temp_checkouts_and_standalone_virtual_envs_with_installed_packages_go() {
        let (_g, root) = temp("temp-packages");
        let s = Scope {
            sweep: Sweep::Low,
            ..scope(&root)
        };
        let entry = root.join("tmp/tico-qa-1.abc");
        let venv = root.join("tmp/old-venv");
        tico_scratch_clone(&entry);
        for rel in [
            "repo/node_modules/undici/lib/web/cookies/index.js",
            "repo/node_modules/@scope/package/lib/credentials.json",
            "repo/node_modules/cookies/index.js",
            "repo/.venv/lib/python3.15/site-packages/botocore/credentials.py",
            "repo/.venv/lib/python3.15/dist-packages/pkg/auth.json",
        ] {
            file(&entry.join(rel), 4096);
        }
        file(
            &venv.join("lib/python3.15/site-packages/botocore/tokens.py"),
            4096,
        );
        file(
            &venv.join("lib/python3.15/site-packages/certifi/cacert.pem"),
            4096,
        );
        let repo = entry.join("repo");
        for name in ["undici", "@scope/package", "cookies"] {
            npm_manifest(&repo.join("node_modules").join(name), name);
        }
        wheel_record(
            &repo.join(".venv/lib/python3.15/site-packages"),
            "botocore",
            "botocore/credentials.py,,\n",
        );
        wheel_record(
            &repo.join(".venv/lib/python3.15/dist-packages"),
            "pkg",
            "pkg/auth.json,,\n",
        );
        let site = venv.join("lib/python3.15/site-packages");
        wheel_record(&site, "botocore", "botocore/tokens.py,,\n");
        wheel_record(&site, "certifi", "certifi/cacert.pem,,\n");
        for path in [&entry, &venv] {
            age_tree(path, 5.0 * 3600.0);
        }
        let tally = clean_sweep(&s, &|| false, &|| Some(HashSet::new()), &|| None);
        assert_eq!(tally.classes[&Class::Tmp].0, 2);
        assert!(!entry.exists() && !venv.exists());
    }

    #[test]
    fn a_browser_profile_keeps_an_old_temp_entry() {
        let (_g, root) = temp("temp-browser");
        let s = scope(&root);
        let entry = root.join("tmp/old-profile");
        for rel in ["Default/Cookies", "Default/Login Data", "Local State"] {
            file(&entry.join(rel), 4096);
        }
        age_tree(&entry, 2.0 * TMP_AGE);
        assert!(plan(&s).iter().all(|c| c.path != entry));
        assert_eq!(remove(&forged(Class::Tmp, &entry), &s), 0);
        assert!(entry.join("Default/Cookies").exists());
    }

    #[test]
    fn a_copied_profile_inside_node_modules_keeps_the_checkout() {
        let (_g, root) = temp("temp-browser-under-npm");
        let s = scope(&root);
        for has_manifest in [false, true] {
            let entry = root
                .join("tmp")
                .join(format!("tico-qa-profile-{has_manifest}"));
            tico_scratch_clone(&entry);
            age_tree(&entry, 2.0 * TMP_AGE);
            let candidate = plan(&s).into_iter().find(|c| c.path == entry).unwrap();
            let package = entry.join("repo/node_modules/saved");
            if has_manifest {
                npm_manifest(&package, "saved");
            }
            for rel in ["Default/Cookies", "Default/Login Data", "Local State"] {
                file(&package.join(rel), 4096);
            }
            age_tree(&entry, 2.0 * TMP_AGE);
            assert!(plan(&s).iter().all(|c| c.path != entry));
            assert_eq!(remove(&candidate, &s), 0);
            assert!(package.join("Default/Cookies").exists());
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn a_tico_checkout_opened_after_planning_stays() {
        let (_g, root) = temp("tico-open");
        let s = Scope {
            sweep: Sweep::Low,
            ..scope(&root)
        };
        let entry = root.join("tmp/tico-qa-1.abc");
        tico_scratch_clone(&entry);
        assert!(plan(&s).iter().any(|c| c.path == entry));
        let source = entry.join("repo/backend/credentials.py");
        let _open_file = std::fs::File::open(&source).unwrap();
        let held = || {
            let paths = held_paths().expect("process paths are available on Linux");
            assert!(paths.contains(&source));
            Some(paths)
        };
        let tally = clean_sweep(&s, &|| false, &held, &|| None);
        assert!(!tally.classes.contains_key(&Class::Tmp));
        assert!(entry.exists());
    }

    #[test]
    fn a_scratch_clone_holding_a_sign_in_or_a_link_into_a_denied_folder_stays() {
        let (_g, root) = temp("scratch-secret");
        let s = deny_scope(&root);
        let home = root.join("home");
        let clone = root.join("tmp/qa43720");
        file(&home.join(".ssh/config"), 10);
        for rel in [
            "repo/auth.json",
            "repo/.config/id_ed25519",
            "repo/src/Cookies",
            // A loose name in the entry but outside the clone is no source of it.
            "notes-token.txt",
        ] {
            scratch_clone(&clone);
            file(&clone.join(rel), 10);
            age_tree(&clone, 2.0 * 86400.0);
            assert!(plan(&s).iter().all(|c| c.path != clone), "{rel}");
            assert_eq!(remove(&forged(Class::Tmp, &clone), &s), 0, "{rel}");
            assert!(clone.join(rel).exists(), "{rel}");
            std::fs::remove_file(clone.join(rel)).unwrap();
        }
        std::os::unix::fs::symlink(home.join(".ssh"), clone.join("repo/ssh")).unwrap();
        assert!(plan(&s).iter().all(|c| c.path != clone));
        assert_eq!(remove(&forged(Class::Tmp, &clone), &s), 0);
        assert!(home.join(".ssh/config").exists() && clone.join("repo/src/token.ts").exists());
    }

    #[test]
    fn a_loose_token_or_key_file_in_the_temp_folder_outside_a_clone_stays() {
        let (_g, root) = temp("scratch-loose");
        let s = scope(&root);
        let tmp = root.join("tmp");
        for rel in ["api-token.txt", "priv.pem", "tls.key", "notes/token.txt"] {
            file(&tmp.join(rel), 10);
            age_tree(&tmp, 2.0 * 86400.0);
            let entry = tmp.join(Path::new(rel).components().next().unwrap());
            assert!(plan(&s).iter().all(|c| c.path != entry), "{rel}");
            assert_eq!(remove(&forged(Class::Tmp, &entry), &s), 0, "{rel}");
            assert!(tmp.join(rel).exists(), "{rel}");
        }
    }

    #[test]
    fn a_fresh_held_or_still_linked_scratch_clone_stays() {
        let (_g, root) = temp("scratch-live");
        let mut s = scope(&root);
        let clone = root.join("tmp/tico-qa-1.abc");
        tico_scratch_clone(&clone);
        // Touched within the day.
        file(&clone.join("repo/src/new.ts"), 10);
        assert!(plan(&s).iter().all(|c| c.path != clone));
        std::fs::remove_file(clone.join("repo/src/new.ts")).unwrap();
        age_tree(&clone, 2.0 * 86400.0);
        // A process holds something in it, at planning or only by removal.
        let open = clone.join("repo/src/token.ts");
        s.held = Some(HashSet::from([open.clone()]));
        assert!(plan(&s).iter().all(|c| c.path != clone));
        assert_eq!(remove(&forged(Class::Tmp, &clone), &s), 0);
        s.held = Some(HashSet::new());
        // A worktree outside it still uses its clone; once that worktree is gone, the clone may go.
        let outside = root.join("ws/elsewhere");
        file(&outside.join(".git"), 10);
        let registration = clone.join("repo/.git/worktrees/elsewhere");
        std::fs::create_dir_all(&registration).unwrap();
        std::fs::write(
            registration.join("gitdir"),
            format!("{}\n", outside.join(".git").display()),
        )
        .unwrap();
        age_tree(&clone, 2.0 * 86400.0);
        assert!(plan(&s).iter().all(|c| c.path != clone));
        assert_eq!(remove(&forged(Class::Tmp, &clone), &s), 0);
        // Named relatively, climbing out of the entry with `..`, it is still outside.
        std::fs::write(
            registration.join("gitdir"),
            "../../../../../../ws/elsewhere/.git\n",
        )
        .unwrap();
        assert!(registration
            .join("../../../../../../ws/elsewhere/.git")
            .exists());
        age_tree(&clone, 2.0 * 86400.0);
        assert!(plan(&s).iter().all(|c| c.path != clone));
        assert_eq!(remove(&forged(Class::Tmp, &clone), &s), 0);
        // An empty or symlinked registration cannot vouch for anything.
        std::fs::write(registration.join("gitdir"), "").unwrap();
        assert_eq!(remove(&forged(Class::Tmp, &clone), &s), 0);
        std::fs::remove_file(registration.join("gitdir")).unwrap();
        std::os::unix::fs::symlink(clone.join("repo/src/token.ts"), registration.join("gitdir"))
            .unwrap();
        assert_eq!(remove(&forged(Class::Tmp, &clone), &s), 0);
        std::fs::remove_file(registration.join("gitdir")).unwrap();
        std::fs::write(
            registration.join("gitdir"),
            format!("{}\n", outside.join(".git").display()),
        )
        .unwrap();
        std::fs::remove_dir_all(&outside).unwrap();
        age_tree(&clone, 2.0 * 86400.0);
        let c = plan(&s).into_iter().find(|c| c.path == clone).unwrap();
        assert!(remove(&c, &s) > 0);
        assert!(!clone.exists());
    }

    /// Every folder the hard denylist covers, under `home` and the runner's own folders.
    fn denied_folders(root: &Path, home: &Path) -> Vec<PathBuf> {
        let mut out: Vec<PathBuf> = HOME_DENY
            .iter()
            .map(|d| home.join(d.replace('*', "-x")))
            .collect();
        out.extend([
            root.join("state-r1"),
            root.join("state-r1/browsers/default"),
            root.join("config/profiles/acme"),
            root.join("profile-dirs/acme"),
            home.join(".SSH"),
            home.join(".config/Google-Chrome/Default"),
        ]);
        out
    }

    fn deny_scope(root: &Path) -> Scope {
        let mut s = scope(root);
        s.keep = vec![
            root.join("state-r1"),
            root.join("config/runner.json"),
            root.join("config/profiles"),
            root.join("profile-dirs/acme"),
        ];
        s
    }

    #[test]
    fn the_denylist_refuses_every_sign_in_credential_browser_and_runner_folder() {
        let (_g, root) = temp("deny");
        let s = deny_scope(&root);
        let home = root.join("home");
        let deny = Deny::of(&s);
        for d in denied_folders(&root, &home) {
            // The folder itself, anything inside it, and any folder holding it.
            assert!(deny.refuses(&d), "{}", d.display());
            assert!(deny.refuses(&d.join("inner/file")), "{}", d.display());
            assert!(deny.refuses(d.parent().unwrap()), "{}", d.display());
        }
        for f in ["config/runner.json", "config"] {
            assert!(deny.refuses(&root.join(f)), "{f}");
        }
        assert!(deny.refuses(&home) && deny.refuses(&home.join(".cache")));
        assert!(deny.refuses(&home.join(".cache/pip/../../.ssh/id")));
        // The allowlisted caches themselves are not denied.
        for c in HOME_CACHES {
            assert!(!deny.refuses(&home.join(c)), "{c}");
        }
        assert!(!deny.refuses(&root.join("ws/tasks/done1/acme__app/target")));
        // A denied folder as the temp folder (TMPDIR pointed into it): nothing in it is planned or removed.
        for d in denied_folders(&root, &home) {
            let entry = d.join("old-leftover");
            file(&entry.join("blob"), 4096);
            age_tree(&entry, 2.0 * 86400.0);
            let mut t = s.clone();
            t.temps = vec![d.clone()];
            assert!(
                plan(&t).iter().all(|c| !c.path.starts_with(&d)),
                "{}",
                d.display()
            );
            assert_eq!(
                remove(&forged(Class::Tmp, &entry), &t),
                0,
                "{}",
                d.display()
            );
            assert!(entry.join("blob").exists());
        }
        // A home folder inside the temp folder: the temp entry holding it is never planned.
        let mut t = s.clone();
        let tmp_home = root.join("tmp/home-in-tmp");
        file(&tmp_home.join(".ssh/id_x"), 10);
        file(&tmp_home.join("plain"), 10);
        age_tree(&tmp_home, 2.0 * 86400.0);
        t.home = Some(tmp_home.clone());
        assert!(plan(&t).iter().all(|c| c.path != tmp_home));
        assert_eq!(remove(&forged(Class::Tmp, &tmp_home), &t), 0);
        // A profile kept inside an allowlisted cache keeps that cache.
        let mut t = s.clone();
        home_caches_filled(&home);
        t.keep.push(home.join(".cache/pip/http/profile"));
        assert!(plan(&t).iter().all(|c| c.path != home.join(".cache/pip")));
        assert_eq!(
            remove(&forged(Class::HomeCache, &home.join(".cache/pip")), &t),
            0
        );
        assert!(home.join(".cache/pip/http/a/b/c1").exists());
    }

    #[test]
    fn a_tree_holding_a_credential_name_or_a_link_into_a_denied_folder_is_never_planned_or_removed()
    {
        let (_g, root) = temp("tripwire");
        let s = deny_scope(&root);
        let home = root.join("home");
        let pip = home.join(".cache/pip");
        let names = [
            "Cookies",
            "Login Data",
            "Local State",
            ".credentials.json",
            "auth.json",
            "hosts.yml",
            "credentials",
            "credentials.toml",
            "refresh_token",
            "GH_TOKEN.txt",
            "id_ed25519",
            "server.pem",
            "tls.KEY",
        ];
        for name in names {
            home_caches_filled(&home);
            file(&pip.join("http/deep").join(name), 10);
            assert!(
                plan(&s).iter().all(|c| c.path != pip),
                "{name} did not keep the cache"
            );
            assert_eq!(remove(&forged(Class::HomeCache, &pip), &s), 0, "{name}");
            assert!(pip.join("http/deep").join(name).exists());
            std::fs::remove_file(pip.join("http/deep").join(name)).unwrap();
        }
        // The other caches, holding nothing of the kind, still go.
        assert!(plan(&s)
            .iter()
            .any(|c| c.path == home.join(".npm/_cacache")));
        // The same names keep a finished task's rebuildable folder and an old temp entry.
        let modules = root.join("ws/tasks/done1/acme__app/node_modules");
        file(&modules.join("pkg/index.js"), 4096);
        file(&modules.join("pkg/auth.json"), 10);
        let old = root.join("tmp/old-session");
        file(&old.join("Default/Cookies"), 4096);
        age_tree(&old, 2.0 * 86400.0);
        let got = planned(&s);
        assert!(got.iter().all(|(_, p)| *p != modules && *p != old));
        assert_eq!(remove(&forged(Class::FinishedTaskCache, &modules), &s), 0);
        assert_eq!(remove(&forged(Class::Tmp, &old), &s), 0);
        assert!(modules.join("pkg/index.js").exists() && old.join("Default/Cookies").exists());
        // A symlink in an allowlisted cache that points at a denied folder (absolute, relative, or at the runner's
        // state) keeps the cache, and what it points at is never touched.
        file(&home.join(".ssh/config"), 10);
        file(&root.join("state-r1/browsers/default/prefs"), 10);
        let uv = home.join(".cache/uv");
        for (name, to) in [
            ("abs", home.join(".ssh")),
            ("rel", PathBuf::from("../../../../.ssh")),
            ("state", root.join("state-r1/browsers")),
            ("chrome", home.join(".config/google-chrome")),
        ] {
            file(&uv.join("archive-v0/x/blob"), 4096);
            std::os::unix::fs::symlink(&to, uv.join("archive-v0/x").join(name)).unwrap();
            assert!(plan(&s).iter().all(|c| c.path != uv), "{name}");
            assert_eq!(remove(&forged(Class::HomeCache, &uv), &s), 0, "{name}");
            std::fs::remove_file(uv.join("archive-v0/x").join(name)).unwrap();
        }
        assert!(home.join(".ssh/config").exists());
        assert!(root.join("state-r1/browsers/default/prefs").exists());
        // With nothing of the kind left, the cache goes.
        let c = plan(&s).into_iter().find(|c| c.path == uv).unwrap();
        assert!(remove(&c, &s) > 0);
    }

    #[test]
    fn a_packages_own_token_or_pem_file_does_not_keep_its_cache_but_a_sign_in_inside_one_does() {
        let (_g, root) = temp("packages");
        let s = deny_scope(&root);
        let home = root.join("home");
        let app = root.join("ws/tasks/done1/acme__app");
        let modules = app.join("node_modules");
        let venv = app.join(".venv");
        let uv = home.join(".cache/uv");
        let src = home.join(".cargo/registry/src");
        let fill = || {
            file(&venv.join("pyvenv.cfg"), 10);
            file(&modules.join("postcss/lib/tokenize.js"), 4096);
            file(&modules.join("@babel/parser/lib/tokens.key"), 10);
            file(
                &venv.join("lib/python3.12/site-packages/certifi/cacert.pem"),
                4096,
            );
            file(
                &venv.join("lib/python3.12/site-packages/packaging/_tokenizer.py"),
                10,
            );
            file(&uv.join("archive-v0/abc123/certifi/cacert.pem"), 4096);
            file(
                &src.join("index.crates.io-1/cssparser-0.38.0/src/tokenizer.rs"),
                4096,
            );
        };
        fill();
        // A realistic package's own tokenize.js, cacert.pem or tokenizer.rs: planned and removed.
        let got = plan(&s);
        for want in [&modules, &venv, &uv, &src] {
            let c = got.iter().find(|c| c.path == *want);
            assert!(c.is_some(), "{} not planned", want.display());
            assert!(remove(c.unwrap(), &s) > 0, "{}", want.display());
            assert!(!want.exists());
        }
        // A sign-in file or a link into a denied folder inside a package's own files: refused.
        file(&home.join(".ssh/config"), 10);
        let inside: [(&Path, &str); 4] = [
            (&modules, "pkg/Cookies"),
            (&venv, "lib/python3.12/site-packages/pkg/auth.json"),
            (&uv, "archive-v0/abc123/pkg/credentials.json"),
            (&src, "index.crates.io-1/crate-1.0/id_ed25519"),
        ];
        for (tree, rel) in inside {
            fill();
            file(&tree.join(rel), 10);
            assert!(plan(&s).iter().all(|c| c.path != tree), "{rel}");
            let class = if tree.starts_with(&home) {
                Class::HomeCache
            } else {
                Class::FinishedTaskCache
            };
            assert_eq!(remove(&forged(class, tree), &s), 0, "{rel}");
            assert!(tree.join(rel).exists());
            std::fs::remove_file(tree.join(rel)).unwrap();
        }
        for tree in [&modules, &uv] {
            fill();
            let link = tree.join(if tree == &modules {
                "pkg/lib/link"
            } else {
                "archive-v0/abc123/link"
            });
            std::fs::create_dir_all(link.parent().unwrap()).unwrap();
            std::os::unix::fs::symlink(home.join(".ssh"), &link).unwrap();
            assert!(plan(&s).iter().all(|c| c.path != *tree));
            let class = if tree == &uv {
                Class::HomeCache
            } else {
                Class::FinishedTaskCache
            };
            assert_eq!(remove(&forged(class, tree), &s), 0);
            std::fs::remove_file(&link).unwrap();
        }
        assert!(home.join(".ssh/config").exists());
        // A token-named file outside any package (straight in node_modules) still keeps the folder.
        fill();
        file(&modules.join("server.pem"), 10);
        assert!(plan(&s).iter().all(|c| c.path != modules));
        assert_eq!(remove(&forged(Class::FinishedTaskCache, &modules), &s), 0);
    }

    #[test]
    fn a_walk_past_its_entry_cap_or_with_an_unread_folder_keeps_the_tree() {
        let (_g, root) = temp("cap");
        let tree = root.join("tmp/many");
        for i in 0..10 {
            file(&tree.join(format!("f{i}")), 10);
        }
        let dev = device(&root).unwrap();
        let full = walk_capped(&tree, dev, None, 100);
        assert!(full.plain() && !full.capped);
        let capped = walk_capped(&tree, dev, None, 5);
        assert!(capped.capped && !capped.plain());
        let unread = Tree {
            unread: true,
            ..Default::default()
        };
        assert!(!unread.plain());
    }

    #[test]
    fn a_relative_keep_path_is_resolved_and_still_protected() {
        let cwd = std::env::current_dir().unwrap();
        let got = resolved(vec![
            PathBuf::from("src"),
            PathBuf::from("not-there-keep/state"),
            PathBuf::new(),
        ]);
        assert_eq!(
            got,
            vec![
                cwd.join("src").canonicalize().unwrap(),
                cwd.join("not-there-keep/state")
            ]
        );
        let s = Scope {
            keep: got,
            ..Default::default()
        };
        let deny = Deny::of(&s);
        assert!(deny.refuses(&cwd.join("src/disk_clean.rs")));
        assert!(deny.refuses(&cwd.join("not-there-keep/state/browsers")));
        assert!(deny.refuses(&cwd));
        assert!(!deny.refuses(&cwd.join("target")));
    }

    #[test]
    fn package_archives_named_for_tokens_go_but_exact_secrets_beside_them_stay() {
        let (_g, root) = temp("archives");
        let s = deny_scope(&root);
        let home = root.join("home");
        let pip = home.join(".cache/pip");
        let crates = home.join(".cargo/registry/cache");
        let target = root.join("ws/tasks/done1/acme__app/target");
        let fill = || {
            file(
                &pip.join("wheels/ab/tiktoken-0.7.0-cp312-manylinux.whl"),
                4096,
            );
            file(&pip.join("wheels/cd/tokenizers-0.19.1.tar.gz"), 10);
            file(
                &crates.join("index.crates.io-1/jsonwebtoken-9.3.0.crate"),
                4096,
            );
            cargo_target(&target);
            file(&target.join("debug/deps/libjsonwebtoken-1a2b.rlib"), 4096);
            file(&target.join("debug/deps/libjsonwebtoken-1a2b.rmeta"), 10);
            file(&target.join("debug/deps/jsonwebtoken-1a2b.d"), 10);
        };
        fill();
        let got = plan(&s);
        for want in [&pip, &crates, &target] {
            let c = got.iter().find(|c| c.path == *want);
            assert!(c.is_some(), "{} not planned", want.display());
            assert!(remove(c.unwrap(), &s) > 0, "{}", want.display());
        }
        // An exact sign-in name beside them, or a loose one that is no package file, still keeps the tree.
        for (tree, rel) in [
            (&pip, "wheels/ab/auth.json"),
            (&pip, "wheels/ab/credentials.zip"),
            (&crates, "index.crates.io-1/id_rsa"),
            (&target, "debug/token.json"),
        ] {
            fill();
            file(&tree.join(rel), 10);
            assert!(plan(&s).iter().all(|c| c.path != *tree), "{rel}");
            let class = if tree.starts_with(&home) {
                Class::HomeCache
            } else {
                Class::FinishedTaskCache
            };
            assert_eq!(remove(&forged(class, tree), &s), 0, "{rel}");
            assert!(tree.join(rel).exists());
            std::fs::remove_file(tree.join(rel)).unwrap();
        }
        // pre-commit's cache is not on the allowlist: its hook repositories are checkouts.
        file(&home.join(".cache/pre-commit/repo1/.git/HEAD"), 10);
        assert!(plan(&s)
            .iter()
            .all(|c| !c.path.starts_with(home.join(".cache/pre-commit"))));
    }

    #[test]
    fn low_sweep_reclaims_six_hour_scratch_clone_while_daily_keeps_it_and_two_hour_stays_in_both() {
        assert_eq!(Sweep::Daily.tmp_age(), TMP_AGE);
        assert_eq!(Sweep::Low.tmp_age(), LOW_TMP_AGE);
        assert_eq!(TMP_AGE, 24.0 * 3600.0);
        assert_eq!(LOW_TMP_AGE, 4.0 * 3600.0);
        let (_g, root) = temp("tmp-cutoff");
        let six_h = root.join("tmp/qa-6h");
        let two_h = root.join("tmp/qa-2h");
        scratch_clone(&six_h);
        age_tree(&six_h, 6.0 * 3600.0);
        scratch_clone(&two_h);
        age_tree(&two_h, 2.0 * 3600.0);
        // Daily preventive sweep (24h cutoff) keeps both.
        let daily = Scope {
            sweep: Sweep::Daily,
            ..scope(&root)
        };
        assert!(plan(&daily)
            .iter()
            .all(|c| c.path != six_h && c.path != two_h));
        // Low-disk sweep (4h cutoff) cleans the 6h-old scratch clone and keeps the 2h-old one.
        let low = Scope {
            sweep: Sweep::Low,
            ..scope(&root)
        };
        let got = plan(&low);
        assert!(got.iter().all(|c| c.path != two_h));
        let c = got.into_iter().find(|c| c.path == six_h).unwrap();
        assert_eq!(c.class, Class::Tmp);
        assert!(remove(&c, &low) >= 4096);
        assert!(!six_h.exists());
        assert!(two_h.join("repo/src/token.ts").exists());
    }

    #[tokio::test]
    async fn docker_build_cache_prune_command_is_bounded_and_only_prunes_stale_build_cache() {
        assert_eq!(
            DOCKER_PRUNE,
            &["builder", "prune", "-af", "--filter", "until=24h"]
        );
        assert_eq!(DOCKER_PRUNE_TIMEOUT, Duration::from_secs(60));
        for forbidden in ["system", "container", "volume", "image"] {
            assert!(!DOCKER_PRUNE.contains(&forbidden), "{forbidden}");
        }
        assert_eq!(docker_reclaimed_line("ID\tRECLAIMABLE\nTotal:\t0B\n"), None);
        assert_eq!(
            docker_reclaimed_line("ID\tRECLAIMABLE\nTotal:\t3.6GB\n"),
            Some("Total:\t3.6GB")
        );
        assert_eq!(
            docker_reclaimed_line("Deleted:\nabc\n\nTotal reclaimed space: 10.9GB\n"),
            Some("Total reclaimed space: 10.9GB")
        );
        let env = env();
        // Missing binary never fails or panics.
        assert_eq!(
            run_docker_prune(
                "tico-no-such-docker-binary-xyz",
                DOCKER_PRUNE,
                &env,
                Duration::from_secs(5),
            )
            .await,
            None
        );
        // Non-zero exit (e.g. daemon not running or permission denied) returns None.
        assert_eq!(
            run_docker_prune("/bin/sh", &["-c", "exit 1"], &env, Duration::from_secs(5)).await,
            None
        );
        // Hanging process is killed when the timeout expires.
        let started = Instant::now();
        assert_eq!(
            run_docker_prune(
                "/bin/sh",
                &["-c", "sleep 10"],
                &env,
                Duration::from_millis(100),
            )
            .await,
            None
        );
        assert!(started.elapsed() < Duration::from_secs(5));
        // Successful fake docker script receives DOCKER_PRUNE args and reports reclaimed space.
        let (_g, root) = temp("fake-docker");
        let script = root.join("fake-docker.sh");
        std::fs::write(
            &script,
            "#!/bin/sh\necho \"args:$*\"\necho \"Total: 3.6GB\"\n",
        )
        .unwrap();
        std::fs::set_permissions(&script, std::os::unix::fs::PermissionsExt::from_mode(0o755))
            .unwrap();
        let out = run_docker_prune(
            script.to_str().unwrap(),
            DOCKER_PRUNE,
            &env,
            Duration::from_secs(5),
        )
        .await
        .unwrap();
        assert!(out.contains("args:builder prune -af --filter until=24h"));
        assert_eq!(docker_reclaimed_line(&out), Some("Total: 3.6GB"));
    }

    #[test]
    fn the_report_names_each_class_and_whether_the_disk_is_still_low() {
        let mut t = Tally::default();
        t.add(Class::Tmp, 100);
        t.add(Class::Tmp, 50);
        t.add(Class::FinishedTaskCache, 1000);
        let r = report(&t, 10, 20, 30, 0.0);
        assert_eq!(r["freed_bytes"], 1150);
        assert_eq!(r["still_low"], true);
        assert_eq!(
            r["classes"][0],
            json!({"kind": "tmp", "count": 2, "bytes": 150})
        );
        assert_eq!(r["at"], "1970-01-01T00:00:00+00:00");
    }

    #[tokio::test]
    async fn migrated_project_only_loses_old_private_generated_folders() {
        let (_g, root) = temp("migrated");
        let mut s = scope(&root);
        let project = s.workspace.join("bot-qa.data/task/head");
        pushed_checkout(&root, &project);
        let deps = project.join("node_modules");
        let build = project.join(".next");
        std::fs::write(project.join(".gitignore"), "node_modules/\n.next/\n").unwrap();
        file(&project.join("package.json"), 64);
        file(&project.join("package-lock.json"), 64);
        git(&project, &["add", "."]);
        git(&project, &["commit", "-qm", "project"]);
        git(&project, &["push", "-q", "origin", "main"]);
        file(&deps.join(".package-lock.json"), 4096);
        file(&build.join("BUILD_ID"), 16);
        file(&build.join("build-manifest.json"), 4096);
        let active = HashSet::from(["bot-qa".to_owned()]);
        let cleaner = DiskClean::new();
        cleaner.set_assigned_dirs(Some(active.clone()));
        *cleaner.last_generated.lock().unwrap() = Some(Instant::now());
        cleaner.set_assigned_dirs(Some(HashSet::new()));
        assert!(cleaner.last_generated.lock().unwrap().is_none());
        assert!(migrated_candidates(&s).is_empty());
        s.assigned_dirs = Some(HashSet::new());
        let candidates = migrated_candidates(&s);
        assert_eq!(candidates.len(), 2);
        let node = candidates.iter().find(|c| c.path == deps).unwrap();
        let next = candidates.iter().find(|c| c.path == build).unwrap();
        assert!(git_clear(node, &env()).await);
        assert_eq!(remove(node, &s), 0); // Recent.
        age_tree(&deps, ORPHAN_DATA_AGE + 600.);
        age_tree(&build, ORPHAN_DATA_AGE + 600.);
        s.assigned_dirs = Some(active);
        assert_eq!(remove(node, &s), 0); // Returned after planning.
        s.assigned_dirs = Some(HashSet::new());
        s.held = Some(HashSet::from([project.clone()]));
        assert_eq!(remove(next, &s), 0);
        s.held = Some(HashSet::new());
        let other = s.workspace.join("bot-active.data");
        std::fs::create_dir_all(&other).unwrap();
        std::os::unix::fs::symlink(&deps, other.join("node_modules")).unwrap();
        assert!(migrated_candidates(&s).iter().all(|c| c.path != deps));
        git(&project, &["add", "-f", "node_modules/.package-lock.json"]);
        assert!(!git_clear(node, &env()).await);
        git(&project, &["reset", "-q", "HEAD"]);
        assert!(git_clear(next, &env()).await);
        assert_eq!(remove_if(next, &s, || false), 0);
        assert!(remove(next, &s) > 0);
        assert!(project.join("package.json").exists() && deps.exists() && !build.exists());
        assert_eq!(remove(next, &s), 0);
    }

    #[test]
    fn orphaned_bot_data_is_removed_only_when_unassigned_old_unheld_and_safe() {
        let (_g, root) = temp("orphan-data");
        let base = scope(&root);
        let ws = &base.workspace;
        let old = ORPHAN_DATA_AGE + 600.0;
        let fresh = 3600.0;

        // Assigned bot's .data (>24h old): must stay.
        let active = ws.join("bot-active.data");
        file(&active.join("scratch/f.bin"), 4096);
        age_tree(&active, old);

        // Unassigned bot's .data (<24h old): must stay (grace window).
        let recent = ws.join("bot-recent.data");
        file(&recent.join("scratch/f.bin"), 4096);
        age_tree(&recent, fresh);

        // Old unassigned scratch data can go, but never discard a checkout wholesale.
        let moved = ws.join("bot-moved.data");
        let project = ws.join("bot-with-work.data/q123");
        file(&project.join(".git/HEAD"), 32);
        file(&project.join("src/work.ts"), 4096);
        age_tree(project.parent().unwrap(), old);
        file(&moved.join("cache.bin"), 4096);
        age_tree(&moved, old);

        // Unassigned legacy emp-*.data (>24h old): goes.
        let legacy = ws.join("emp-old.data");
        file(&legacy.join("cache.bin"), 32768);
        age_tree(&legacy, old);

        // Unassigned bot's .data holding an exact-name credential file: refused.
        let secret = ws.join("bot-secret.data");
        file(&secret.join("auth.json"), 128);
        age_tree(&secret, old);

        // Unassigned bot's .data held by a live process: kept.
        let held_dir = ws.join("bot-held.data");
        let held_file = held_dir.join("open.log");
        file(&held_file, 4096);
        age_tree(&held_dir, old);

        // Non-bot folder ending in .data: never touched.
        let other = ws.join("custom.data");
        file(&other.join("f.bin"), 4096);
        age_tree(&other, old);

        // With assigned_dirs=None, nothing is planned.
        assert!(plan(&base)
            .iter()
            .all(|c| c.class != Class::OrphanedBotData));

        let mut s = Scope {
            held: Some(HashSet::from([held_file.canonicalize().unwrap()])),
            assigned_dirs: Some(HashSet::from(["bot-active".to_string()])),
            ..base
        };
        let planned: Vec<Candidate> = plan(&s)
            .into_iter()
            .filter(|c| c.class == Class::OrphanedBotData)
            .collect();
        let names: Vec<String> = planned
            .iter()
            .map(|c| c.path.file_name().unwrap().to_string_lossy().into_owned())
            .collect();
        // Largest first (emp-old.data has 32768 bytes > bot-moved.data).
        assert_eq!(names, vec!["emp-old.data", "bot-moved.data"]);

        // Re-check inside remove(): adding bot-moved back to assigned_dirs blocks removal.
        s.assigned_dirs
            .as_mut()
            .unwrap()
            .insert("bot-moved".to_string());
        assert_eq!(remove(&planned[1], &s), 0);
        assert!(moved.exists());

        // Removing bot-moved from assigned_dirs lets both go.
        s.assigned_dirs.as_mut().unwrap().remove("bot-moved");
        assert!(remove(&planned[0], &s) >= 8192);
        assert!(remove(&planned[1], &s) >= 4096);
        assert!(!legacy.exists());
        assert!(!moved.exists());
        assert!(project.join("src/work.ts").exists());
        assert!(active.exists());
        assert!(recent.exists());
        assert!(secret.exists());
        assert!(held_dir.exists());
        assert!(other.exists());
    }
}
