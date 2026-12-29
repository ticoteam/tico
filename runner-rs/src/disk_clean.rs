//! The clean-up a computer runs on its own when its workspace volume runs low (docs/worktrees.md#low-disk). It
//! removes only what nothing can still need, on the workspace's own volume, and stops once the volume is back above
//! the mark:
//!
//! 1. finished tasks' worktrees, through the ordinary cleanup the server asked for (worktrees.rs `act`, which saves
//!    unpushed or uncommitted work first and keeps a tree it cannot save), without the computer's own retry wait;
//! 2. what bots no longer assigned here left: their idle session worktrees (sessions.rs `evict_moved_sessions`, the
//!    work kept in the bot's repository), the Git checkouts in their `.data` folders that hold nothing origin lacks
//!    (`orphan_checkouts`), and old generated folders in the checkouts that stay, whatever else those hold
//!    (`clear_migrated`);
//! 3. rebuildable folders (worktrees.rs `rebuildable`: Cargo `target`, `node_modules`, pytest caches, virtual
//!    environments) in task folders whose every worktree is a finished task's, owned by a bot, not kept for a
//!    person and not in use, and never one Git tracks or a checkout holding anything unsaved;
//! 4. on Linux, top-level entries of the temp folder untouched for 4 hours under the low mark (24 hours in the daily
//!    sweep) that no process holds open, a bot's scratch clone included, unless another worktree outside the entry
//!    still hangs off a clone in it;
//! 5. on Linux, package caches in the home folder named in HOME_CACHES (pip, uv, npm, Cargo's registry, Go, Gradle,
//!    Maven and the like) that no process holds anything under: the next build downloads what it needs again;
//! 6. `git worktree prune` in Tico's base clones, one at a time under the lock fetches take. Never `git gc`: a
//!    repack of a large clone outlives the runner's Git time limit, leaves partial packs when stopped, and holds
//!    the clone's lock while other bots' worktree steps wait;
//! 7. on a cloud machine Tico manages, Docker build cache unused for an hour (DOCKER_PRUNE, 60 s timeout,
//!    best-effort): never containers, volumes or images, and never a daemon other projects share;
//! 8. session worktrees (`sessions/bot-<slug>/<task>`) of finished tasks, then open tasks idle a day
//!    (sessions.rs `evict_idle_sessions`): what is unsaved in one stays in the bot's repository, and the next turn on
//!    the task checks it out again with that work.
//!
//! Between the low mark and 35% free, steps 4 (with the 24-hour temp cutoff) and 5 and departed bots' `.data` folders
//! alone run at most once a day (`sweep_mark`), so they do not grow until the volume is low.
//!
//! A start with almost nothing free runs steps 4 and 5 before anything else (`make_room`).
//!
//! Independently of disk pressure, an assignment loss, a start, a wake from sleep and the daily retry check old
//! generated caches inside unassigned scratch checkouts, a bounded number at each heartbeat until none is left.
//! Nothing here asks the server to start a computer: a stopped one is cleaned once something else has started it.
//!
//! Never touched: an open task's folder under `tasks/`, a folder the server lists nothing for, a home-folder cache
//! outside HOME_CACHES, a git checkout outside the temp folder that holds anything origin lacks, bot repositories,
//! Docker containers/volumes/images, and anything on another
//! volume or under a mount point. Before any removal, a path that is, holds or sits inside the runner's state,
//! configuration or subscription profiles, or a sign-in, credential or browser profile in the home folder
//! (HOME_DENY) is refused. Credential-like names in the tree are checked in the same walk that sizes it.
//! In a cache, a package's own file by such a name is let go only when the package's checksum list matches its
//! contents (`checksum_verified`).
//! Temp entries allow source files named `credentials*` inside scratch checkouts, files inside installed packages and
//! what an unpacked crate's checksum list accounts for. A file of another user keeps its entry; on the Docker runner the bot user's are the runner's own
//! (`cleanable_owner`), and a lent turn user's never are. Symlinks into protected locations still keep the tree.
//! Nothing is followed through a symlink, and every path is checked again just before it goes. Each removal is
//! logged with its class and size, and the last run rides on the readiness report (`disk_cleanup`), with the largest leftovers and why each stays.
//! What is left is for the machine's disk to grow (cloud machines do it on their own) or for a person.

use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine as _;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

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
/// Free space a start makes sure of (`make_room`): what a runner held by a full disk takes work again at. With that much
/// a start removes nothing, however small the disk is.
const START_ROOM: u64 = 2 * crate::runner::CLAIM_ROOM;
/// How long the clean-up waits for a worktree pass, before and after asking for finished trees to go.
const PASS_WAIT: Duration = Duration::from_secs(10 * 60);
/// The only Git maintenance the clean-up runs: dropping registrations of worktrees whose folders are gone is quick
/// and writes nothing large.
pub const MAINTENANCE: &[&str] = &["worktree", "prune"];
/// The only Docker clean-up the low-disk pass runs: build cache unused for an hour, on a builder that is Tico's alone
/// (`Builder`). Never touches containers, named volumes or images.
pub const DOCKER_PRUNE: &[&str] = &["builder", "prune", "-af", "--filter", "until=1h"];
/// The computer's own Docker daemon, the only one the prune talks to.
const DOCKER_SOCKET: &str = "/var/run/docker.sock";
/// Maximum time to wait for `docker builder prune`.
const DOCKER_PRUNE_TIMEOUT: Duration = Duration::from_secs(60);

/// At most one preventive sweep of old temp entries and the home folder's package caches this often.
pub const SWEEP_EVERY: Duration = Duration::from_secs(24 * 3600);
/// Departed bots' generated folders removed in one pass; the next heartbeat goes on with the rest.
const MIGRATED_AT_ONCE: usize = 10;
/// What is left and why, as the report lists it: the largest first, at most this many (backend/models.py
/// DiskCleanupReadiness).
const MOST_BLOCKED: usize = 5;
/// Entries of one `site-packages` read for its packages' file lists.
const SITE_ENTRIES: usize = 4096;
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
    MovedSession,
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
            Class::MovedSession => "moved_session_worktree",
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

/// What one pass over departed bots' session worktrees did.
#[derive(Debug, Default)]
pub struct Moved {
    /// Each one removed, with the bytes it freed on the workspace volume.
    pub gone: Vec<(PathBuf, u64)>,
    /// Why each one left behind stayed, and its size.
    pub kept: Vec<(&'static str, u64)>,
}

/// The runner's session worktrees, as the clean-up may take them away (sessions.rs).
pub trait Sessions: Send + Sync + 'static {
    /// Remove the idle session worktrees of bots no longer assigned here, oldest first in bounded batches, until
    /// `enough`; the work in each stays in its bot's repository.
    fn evict_departed<'a>(
        &'a self,
        enough: &'a (dyn Fn() -> bool + Send + Sync),
    ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Moved> + Send + 'a>>;

    /// Remove session worktrees of finished tasks, then open tasks idle a day, until `enough`, the unsaved work in each
    /// staying in its bot's repository; each one removed, with the bytes it freed on the workspace volume.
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
    /// A repository without a checkout is in it: it may be the only copy of its commits.
    bare: bool,
    /// A folder or entry in it could not be read: what it holds is unknown.
    unread: bool,
    /// It has more than WALK_MAX_ENTRIES entries: the walk stopped, and what it holds is unknown.
    capped: bool,
    hardlinked: bool,
    /// A sign-in or credential may be in it (`Guard`): the first entry found that is named like one, or a symlink
    /// into a denied folder. Relative to the tree's root, or the root's own name.
    secret: Option<PathBuf>,
}

impl Tree {
    fn repository(&self) -> bool {
        self.git || self.bare
    }

    /// What rules the removal out, a `.git` aside, as the report names it.
    fn blocker(&self) -> Option<&'static str> {
        [
            (self.secret.is_some(), "credential_name"),
            (self.mount, "mounted"),
            (self.special, "live_file"),
            (self.linked, "linked_worktree"),
            (self.unread, "unreadable"),
            (self.capped, "too_many_entries"),
        ]
        .into_iter()
        .find_map(|(found, cause)| found.then_some(cause))
    }

    /// Why a leftover last changed after `cutoff`, another user's, or ruled out by what it holds stays.
    fn kept_for(&self, cutoff: f64) -> Option<&'static str> {
        self.blocker()
            .or(self.foreign.then_some("foreign_owner"))
            .or((self.newest >= cutoff).then_some("recent"))
    }
}

/// What a walk ahead of a removal also looks for: sign-in and credential names and denied symlink targets.
#[derive(Clone, Copy)]
struct Guard<'a> {
    deny: &'a Deny,
    context: SecretContext,
    /// Checkouts in the tree that Git shows hold nothing origin lacks: they do not keep it, and what they track is
    /// no secret.
    published: &'a [Published],
}

/// A checkout inside a departed bot's data folder that Git shows holds nothing origin lacks (`published`).
#[derive(Debug, Clone)]
struct Published {
    root: PathBuf,
    /// Its own Git folder and the one it shares with its clone's other worktrees.
    git_dirs: Vec<PathBuf>,
    /// Every path Git tracks in it, unchanged, and the folders those are in.
    tracked: HashSet<PathBuf>,
}

/// What every repository's own folder holds.
const BARE_PARTS: &[&str] = &["HEAD", "objects", "refs"];

/// Files Git leaves in a Git folder while something is still going on in it.
const GIT_UNFINISHED: &[&str] = &[
    "index.lock",
    "HEAD.lock",
    "config.lock",
    "packed-refs.lock",
    "shallow.lock",
    "locked",
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
    "sequencer",
    "BISECT_START",
];

fn git_unfinished(git_dirs: &[PathBuf]) -> bool {
    git_dirs.iter().any(|dir| {
        GIT_UNFINISHED
            .iter()
            .any(|name| dir.join(name).symlink_metadata().is_ok())
    })
}

impl Published {
    /// Whether the name of `path` says nothing about a secret: origin has the file, or Git named it after a branch.
    fn vouches(&self, path: &Path) -> bool {
        self.tracked.contains(path)
            || path.strip_prefix(self.root.join(".git")).is_ok_and(|rest| {
                rest.iter()
                    .any(|part| ["refs", "logs", "objects"].iter().any(|own| part == *own))
            })
    }

    /// Whether the runner's own Git gate (gitlocks.rs `recovery_lock`) may have set the time of `path`. Any change
    /// to what the checkout holds also dates a file inside the Git folder.
    fn dated_by_runner(&self, path: &Path) -> bool {
        self.git_dirs.iter().any(|dir| {
            path == dir
                || (path.parent() == Some(dir.as_path())
                    && path.file_name().is_some_and(|n| n == "tico-lock-recovery"))
        })
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum SecretContext {
    /// Rebuildable folders and home caches keep sign-in names even inside packages, except a file its package's own
    /// checksum list accounts for (`checksum_verified`).
    Cache,
    /// An orphaned bot data folder can still hold personal files.
    Orphan,
    /// Temp entries allow installed package contents and a scratch checkout's credential-related source.
    Temp,
    /// Only ordinary browser databases in the harness's disposable profile are expected here.
    AutomationProfile,
}

fn temp_context(path: &Path) -> SecretContext {
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or_default();
    if [
        "playwright_chromiumdev_profile-",
        "puppeteer_dev_chrome_profile-",
    ]
    .iter()
    .any(|prefix| {
        name.strip_prefix(prefix)
            .is_some_and(|suffix| !suffix.is_empty())
    }) {
        SecretContext::AutomationProfile
    } else {
        SecretContext::Temp
    }
}

fn mtime(meta: &std::fs::Metadata) -> f64 {
    meta.mtime() as f64 + meta.mtime_nsec() as f64 / 1e9
}

/// The volume `path` itself is on, the path not followed if a symlink.
fn device(path: &Path) -> Option<u64> {
    path.symlink_metadata().ok().map(|m| m.dev())
}

/// Whether what `owner` owns may go: only this process's own files, and where bot code runs as a user of its own
/// (crate::isolation) that user's too. Root's, any other user's and a lent turn user's (turn_users.rs, which hands
/// its files back itself) stay.
fn cleanable_owner(owner: u32, me: u32, bot: Option<u32>) -> bool {
    owner == me || bot == Some(owner)
}

/// The user bot code runs as, where that is not this process's own.
fn bot_user() -> Option<u32> {
    crate::isolation::identity().map(|(bot, _)| bot)
}

/// Size and age of everything under `root` on volume `dev`, symlinks never followed (a symlink counts as itself
/// only), folders on another volume never entered, at most WALK_MAX_ENTRIES entries; with a `guard`, whether it may
/// hold a sign-in or credential too.
fn walk(root: &Path, dev: u64, guard: Option<Guard>) -> Tree {
    walk_capped(root, dev, guard, WALK_MAX_ENTRIES)
}

fn walk_capped(root: &Path, dev: u64, guard: Option<Guard>, cap: u64) -> Tree {
    let mut tree = Tree::default();
    let (uid, bot) = (unsafe { libc::geteuid() }, bot_user());
    let Ok(meta) = root.symlink_metadata() else {
        return tree;
    };
    let mut stack = vec![(root.to_path_buf(), meta, false)];
    let wheels = WheelFiles::default();
    let mut seen = 0u64;
    while let Some((path, meta, mut credential_source_tree)) = stack.pop() {
        seen += 1;
        if seen > cap {
            tree.capped = true;
            break;
        }
        let kind = meta.file_type();
        let published = guard.map_or(&[][..], |g| g.published);
        if !published.iter().any(|p| p.dated_by_runner(&path)) {
            tree.newest = tree.newest.max(mtime(&meta));
        }
        tree.foreign |= !cleanable_owner(meta.uid(), uid, bot);
        tree.git |= path != root
            && path.file_name().is_some_and(|n| n == ".git")
            && !published
                .iter()
                .any(|p| path.parent() == Some(p.root.as_path()));
        tree.linked |= linked_elsewhere(root, &path, &kind);
        // One secret keeps the tree; the rest of it is still sized, for the report.
        if let Some(g) = guard.filter(|_| tree.secret.is_none()) {
            credential_source_tree |= g.context == SecretContext::Temp
                && kind.is_dir()
                && path
                    .file_name()
                    .is_some_and(|n| n.eq_ignore_ascii_case("credentials"))
                && (in_checkout(root, &path) || crate_of(root, &path).is_some())
                && !in_temp_package(root, &path, &kind, &wheels);
            if secret_in(root, &path, &kind, g, credential_source_tree, &wheels) {
                let rest = path.strip_prefix(root).unwrap_or(&path);
                tree.secret = Some(if rest.as_os_str().is_empty() {
                    path.file_name().unwrap_or_default().into()
                } else {
                    rest.to_path_buf()
                });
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
            let mut parts = 0;
            for entry in entries {
                match entry.and_then(|e| e.path().symlink_metadata().map(|m| (e.path(), m))) {
                    Ok((path, meta)) => {
                        parts += usize::from(
                            path.file_name()
                                .is_some_and(|n| BARE_PARTS.iter().any(|part| n == *part)),
                        );
                        stack.push((path, meta, credential_source_tree));
                    }
                    Err(_) => tree.unread = true,
                }
            }
            // A checkout's own Git folder, and those of its submodules and worktrees in it, are no bare repository.
            tree.bare |= parts == BARE_PARTS.len()
                && !path
                    .strip_prefix(root)
                    .is_ok_and(|rest| rest.iter().any(|part| part == ".git"));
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

/// A package archive or build output, named after its package or source (`tiktoken-0.7.0.whl`,
/// `jsonwebtoken-9.3.0.crate`, `libjsonwebtoken-1a2b.rlib`, `tokenizer.o`), never a token itself.
const PACKAGE_FILES: &[&str] = &[
    ".whl", ".crate", ".tgz", ".tar.gz", ".zip", ".rlib", ".rmeta", ".d", ".o", ".so", ".a",
    ".wasm", ".node", ".pyc", ".pyo", ".d.ts", ".js.map",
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

/// What the packages in one `site-packages` list as installed (every `.dist-info/RECORD`), of the names `secret_in`
/// asks about.
#[derive(Default)]
struct Installed {
    files: HashSet<PathBuf>,
    /// Folders so named that hold a listed file.
    folders: HashSet<PathBuf>,
}

impl Installed {
    /// Missing, unreadable or oversized metadata accounts for nothing, and only simple, relative paths count.
    fn read(site: &Path) -> Installed {
        let mut out = Installed::default();
        let Ok(entries) = std::fs::read_dir(site) else {
            return out;
        };
        let suspect = |path: &Path| {
            path.file_name().is_some_and(|n| {
                let n = n.to_string_lossy().to_lowercase();
                secret_name(&n) || loose_secret_name(&n)
            })
        };
        for entry in entries.take(SITE_ENTRIES).flatten() {
            if !entry
                .file_name()
                .as_encoded_bytes()
                .ends_with(b".dist-info")
                || !entry.file_type().is_ok_and(|kind| kind.is_dir())
            {
                continue;
            }
            let Ok(record) = crate::regular_file::text(
                entry.path().join("RECORD"),
                crate::regular_file::CONTENT,
            ) else {
                continue;
            };
            for (name, _) in record.lines().filter_map(|line| line.split_once(',')) {
                let member = Path::new(name);
                if !member
                    .components()
                    .all(|c| matches!(c, Component::Normal(_)))
                {
                    continue;
                }
                if suspect(member) {
                    out.files.insert(member.to_path_buf());
                }
                for folder in member.ancestors().skip(1).filter(|dir| suspect(dir)) {
                    if !out.folders.contains(folder) {
                        out.folders.insert(folder.to_path_buf());
                    }
                }
            }
        }
        out
    }
}

/// The installed files of each `site-packages` a walk met a suspect name in, read once: an environment has hundreds
/// of packages and as many such names.
#[derive(Default)]
struct WheelFiles(RefCell<HashMap<PathBuf, Installed>>);

impl WheelFiles {
    /// Whether a wheel's installed file list accounts for the path or for a file beneath the directory.
    fn installed(&self, site: &Path, path: &Path, is_dir: bool) -> bool {
        let Ok(relative) = path.strip_prefix(site) else {
            return false;
        };
        let mut sites = self.0.borrow_mut();
        let listed = sites
            .entry(site.to_path_buf())
            .or_insert_with(|| Installed::read(site));
        listed.files.contains(relative) || (is_dir && listed.folders.contains(relative))
    }
}

/// Whether `path` is a source or built file a bundler keeps in `node_modules/.cache` or `node_modules/.vite`. No
/// manifest lists what is there, so any other suspect name in them still keeps the entry.
fn bundler_output(modules: &Path, path: &Path, kind: &std::fs::FileType) -> bool {
    kind.is_file()
        && path.strip_prefix(modules).is_ok_and(|relative| {
            relative
                .iter()
                .next()
                .is_some_and(|first| first == ".cache" || first == ".vite")
        })
        && path
            .file_name()
            .and_then(|n| n.to_str())
            .is_some_and(|n| credential_source_name(&n.to_lowercase()))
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
fn in_temp_package(
    root: &Path,
    path: &Path,
    kind: &std::fs::FileType,
    wheels: &WheelFiles,
) -> bool {
    path.ancestors()
        .skip(1)
        .take_while(|dir| dir.starts_with(root))
        .find_map(|dir| match dir.file_name().and_then(|n| n.to_str()) {
            Some("node_modules") => {
                Some(npm_installed(dir, path) || bundler_output(dir, path, kind))
            }
            Some("site-packages" | "dist-packages") => {
                Some(wheels.installed(dir, path, kind.is_dir()))
            }
            _ => None,
        })
        .unwrap_or(false)
}

/// The sign-in names packages also use for their own source and data (`credentials.py`, a sample `auth.json`).
fn package_sign_in_name(n: &str) -> bool {
    n.starts_with("credentials") || n == "auth.json" || n == "hosts.yml"
}

/// Whether an installed package's own checksum list (a wheel's RECORD, a crate's `.cargo-checksum.json`) names this
/// file with the SHA-256 its contents have now. An unlisted or changed file, one listed without a checksum, or a
/// package without such a list is not accounted for.
fn checksum_verified(root: &Path, path: &Path) -> bool {
    let Ok(contents) = crate::regular_file::read(path, crate::regular_file::CONTENT) else {
        return false;
    };
    let digest = Sha256::digest(&contents);
    path.ancestors()
        .skip(1)
        .take_while(|dir| dir.starts_with(root))
        .any(|dir| {
            path.strip_prefix(dir)
                .ok()
                .and_then(Path::to_str)
                .is_some_and(|name| {
                    crate_lists(dir, name, &hex::encode(digest))
                        || wheel_lists(dir, name, &URL_SAFE_NO_PAD.encode(digest))
                })
        })
}

fn crate_lists(package: &Path, name: &str, sha256: &str) -> bool {
    crate::regular_file::read(
        package.join(".cargo-checksum.json"),
        crate::regular_file::CONTENT,
    )
    .ok()
    .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
    .is_some_and(|list| list["files"][name].as_str() == Some(sha256))
}

/// The unpacked crate in `root` that `path` is in: the nearest folder above it with a crate's own checksum list.
fn crate_of<'a>(root: &Path, path: &'a Path) -> Option<&'a Path> {
    path.ancestors()
        .skip(1)
        .take_while(|dir| dir.starts_with(root))
        .find(|dir| {
            dir.join(".cargo-checksum.json")
                .symlink_metadata()
                .is_ok_and(|m| m.is_file())
        })
}

/// Whether the crate a file is unpacked with lists it with the contents it has now.
fn crate_verified(root: &Path, path: &Path) -> bool {
    crate_of(root, path).is_some_and(|package| {
        let name = path.strip_prefix(package).ok().and_then(Path::to_str);
        let contents = crate::regular_file::read(path, crate::regular_file::CONTENT);
        name.zip(contents.ok()).is_some_and(|(name, contents)| {
            crate_lists(package, name, &hex::encode(Sha256::digest(&contents)))
        })
    })
}

fn wheel_lists(site: &Path, name: &str, sha256: &str) -> bool {
    let Ok(entries) = std::fs::read_dir(site) else {
        return false;
    };
    let line = format!("{name},sha256={sha256},");
    entries.take(SITE_ENTRIES).flatten().any(|entry| {
        entry
            .file_name()
            .as_encoded_bytes()
            .ends_with(b".dist-info")
            && entry.file_type().is_ok_and(|kind| kind.is_dir())
            && crate::regular_file::text(entry.path().join("RECORD"), crate::regular_file::CONTENT)
                .is_ok_and(|record| record.lines().any(|l| l.starts_with(&line)))
    })
}

/// Source, docs and built code. Never a data or configuration format a sign-in is saved in (`.json`, `.yaml`,
/// `.toml`, `.env`, `.txt`, `.key`, `.pem`), nor a script that exports one or a dump that holds one (`.sh`, `.sql`);
/// `.py.json` is a lint baseline named after its source.
const SOURCE_FILES: &[&str] = &[
    ".py", ".pyc", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".js.map", ".rs", ".go", ".java",
    ".rb", ".css", ".html", ".svelte", ".vue", ".swift", ".c", ".h", ".cpp", ".proto", ".md",
    ".py.json",
];

/// Whether a lowercased file name is one source or built code goes by (`.d.ts` is a `.ts`).
fn credential_source_name(name: &str) -> bool {
    SOURCE_FILES.iter().any(|ext| name.ends_with(ext))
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

/// The databases Chromium itself writes in one profile folder. It has renamed Trust Tokens to Private State Tokens.
const PROFILE_DATABASES: &[&str] = &[
    "Cookies",
    "Network/Cookies",
    "Login Data",
    "Trust Tokens",
    "Network/Trust Tokens",
    "Private State Tokens",
    "Network/Private State Tokens",
];

/// SQLite can leave one of these sidecars beside a Chromium database.
/// Local State is JSON, so only its exact name qualifies.
fn automation_database(relative: &str) -> bool {
    if relative == "Local State" {
        return true;
    }
    let Some((profile, file)) = relative.split_once('/') else {
        return false;
    };
    let numbered = profile
        .strip_prefix("Profile ")
        .is_some_and(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()));
    let database = ["-journal", "-wal", "-shm"]
        .into_iter()
        .find_map(|suffix| file.strip_suffix(suffix))
        .unwrap_or(file);
    (profile == "Default" || numbered) && PROFILE_DATABASES.contains(&database)
}

/// Whether the entry at `path` under `root` may be or lead to a sign-in or credential (`Guard`). A symlink that
/// cannot be read counts as one.
fn secret_in(
    root: &Path,
    path: &Path,
    kind: &std::fs::FileType,
    g: Guard,
    credential_source_tree: bool,
    wheels: &WheelFiles,
) -> bool {
    let n = path
        .file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .to_lowercase();
    if g.context == SecretContext::AutomationProfile {
        if kind.is_file()
            && path
                .strip_prefix(root)
                .ok()
                .and_then(Path::to_str)
                .is_some_and(automation_database)
        {
            return false;
        }
        if n == ".ssh" {
            return true;
        }
    }
    let in_verified_crate = || kind.is_file() && crate_verified(root, path);
    if credential_source_tree
        && !(kind.is_dir()
            || (kind.is_file() && credential_source_name(&n) && in_checkout(root, path))
            || in_verified_crate())
    {
        return true;
    }
    let published = g
        .published
        .iter()
        .filter(|p| path.starts_with(&p.root))
        .max_by_key(|p| p.root.components().count());
    // What a published checkout does not track is its build folders.
    let cache = g.context == SecretContext::Cache || published.is_some();
    let packages = || match g.context {
        _ if cache => in_cache_package(root, path),
        SecretContext::Temp => {
            !credential_source_tree
                && !kind.is_symlink()
                && in_temp_package(root, path, kind, wheels)
        }
        SecretContext::Cache | SecretContext::Orphan | SecretContext::AutomationProfile => false,
    };
    let temp = g.context == SecretContext::Temp;
    let suspect = secret_name(&n) || (!kind.is_dir() && loose_secret_name(&n));
    if !suspect || published.is_some_and(|p| p.vouches(path)) {
        // The name says nothing; where a symlink leads still might.
    } else if secret_name(&n) {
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
        let verified = kind.is_file()
            && package_sign_in_name(&n)
            && ((cache && checksum_verified(root, path)) || (temp && in_verified_crate()));
        if !verified && !(temp && (packages() || credential_source)) {
            return true;
        }
    } else if !packages() && !(temp && (in_checkout(root, path) || in_verified_crate())) {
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

/// What stays, by class and cause: how many and their bytes.
type Blocked = BTreeMap<(Class, &'static str), (u64, u64)>;

fn block(blocked: &mut Blocked, class: Class, cause: &'static str, bytes: u64) {
    let e = blocked.entry((class, cause)).or_default();
    e.0 += 1;
    e.1 += bytes;
}

/// A temp entry that stays: its bytes, name and cause, and the name in it that made it a `credential_name`.
type BlockedTemp = (u64, String, &'static str, Option<String>);

/// JSON escapes control characters in file names. The names stay in the computer's own log, out of the cleanup report,
/// and nothing a file holds is in either.
fn blocked_temp_line(largest: &[BlockedTemp]) -> String {
    format!(
        "Tico runner: largest blocked temp entries (bytes, basename, cause, file) {}",
        json!(largest)
    )
}

#[cfg(test)]
pub fn plan(scope: &Scope) -> Vec<Candidate> {
    survey(scope).0
}

/// What the clean-up would remove, in the order it goes, and what it leaves and why. Read-only.
fn survey(scope: &Scope) -> (Vec<Candidate>, Blocked) {
    let (mut out, mut blocked) = (vec![], Blocked::new());
    let mut largest: Vec<BlockedTemp> = vec![];
    let Some((ws, dev)) = workspace_device(scope) else {
        return (out, blocked);
    };
    let deny = Deny::of(scope);
    let guard = |context| {
        Some(Guard {
            deny: &deny,
            context,
            published: &[],
        })
    };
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
                    if deny.refuses(&dir) {
                        continue;
                    }
                    let tree = walk(&dir, dev, guard(SecretContext::Cache));
                    let cause = if scope.held.as_ref().is_some_and(|h| held_under(&dir, h)) {
                        Some("in_use")
                    } else {
                        tree.blocker().or(tree.git.then_some("git_checkout"))
                    };
                    if let Some(cause) = cause {
                        block(&mut blocked, Class::FinishedTaskCache, cause, tree.bytes);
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
                if protected_temp_name(&name) || is_symlink(&path) || deny.refuses(&path) {
                    continue;
                }
                let tree = walk(&path, dev, guard(temp_context(&path)));
                let cause = if held_under(&path, held) {
                    Some("in_use")
                } else {
                    tree.kept_for(cutoff)
                };
                if let Some(cause) = cause {
                    block(&mut blocked, Class::Tmp, cause, tree.bytes);
                    let file = tree.secret.filter(|_| cause == "credential_name");
                    let file = file.map(|f| f.to_string_lossy().into_owned());
                    largest.push((tree.bytes, name, cause, file));
                    largest.sort_unstable_by(|a, b| b.cmp(a));
                    largest.truncate(5);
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
                if assigned.contains(stem) || is_symlink(&path) || deny.refuses(&path) {
                    continue;
                }
                let tree = walk(&path, dev, guard(SecretContext::Orphan));
                let cause = if held_under(&path, held) {
                    Some("in_use")
                } else if tree.repository() {
                    // `orphan_checkouts` asks Git about it, and says why what it leaves stays.
                    continue;
                } else {
                    tree.kept_for(cutoff)
                };
                if let Some(cause) = cause {
                    block(&mut blocked, Class::OrphanedBotData, cause, tree.bytes);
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
            if deny.refuses(&dir) {
                continue;
            }
            let tree = walk(&dir, dev, guard(SecretContext::Cache));
            let cause = if held_under(&dir, held) {
                Some("in_use")
            } else if tree.git {
                Some("git_checkout")
            } else {
                tree.kept_for(f64::INFINITY)
            };
            if let Some(cause) = cause {
                block(&mut blocked, Class::HomeCache, cause, tree.bytes);
                continue;
            }
            if tree.bytes == 0 {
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
    if !largest.is_empty() {
        log(&blocked_temp_line(&largest));
    }
    (out, blocked)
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

/// Whether Git shows nothing under a departed bot's generated folder as tracked, changed or untracked: all of it is
/// ignored. What the rest of its checkout holds does not matter, since none of that goes. Git only reads here, so an
/// abandoned `index.lock` does not stop it. Any Git failure keeps the folder.
async fn subtree_clear(c: &Candidate, env: &Env) -> bool {
    let Some(checkout) = &c.checkout else {
        return false;
    };
    let Some(rel) = c
        .path
        .strip_prefix(checkout)
        .ok()
        .and_then(Path::to_str)
        .filter(|rel| !rel.is_empty())
    else {
        return false;
    };
    // With a broken `.git` here Git would answer for a repository further up.
    let top = worktrees::git(checkout, env, &["rev-parse", "--show-toplevel"], true).await;
    if !top.is_ok_and(|o| {
        let top = Path::new(o.stdout.trim_end_matches('\n')).canonicalize();
        top.is_ok_and(|top| checkout.canonicalize().is_ok_and(|own| own == top))
    }) {
        return false;
    }
    // Taken as it is written: a folder's name may hold what Git reads as a pattern.
    let only = format!(":(literal){rel}");
    for args in [
        &["ls-files", "-z", "--", &only][..],
        &[
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--",
            &only,
        ],
    ] {
        if !worktrees::git(checkout, env, args, true)
            .await
            .is_ok_and(|o| o.stdout.is_empty())
        {
            return false;
        }
    }
    true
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

#[cfg(test)]
pub fn remove(c: &Candidate, scope: &Scope) -> u64 {
    remove_if(c, scope, || true)
}

#[cfg(test)]
fn remove_if(c: &Candidate, scope: &Scope, still_idle: impl FnOnce() -> bool) -> u64 {
    try_remove(c, scope, &[], still_idle).unwrap_or(0)
}

/// Remove one planned candidate after checking it again, `still_idle` last: the bytes freed on the workspace volume,
/// or why it stays. `published`: the checkouts in it that Git showed hold nothing origin lacks.
fn try_remove(
    c: &Candidate,
    scope: &Scope,
    published: &[Published],
    still_idle: impl FnOnce() -> bool,
) -> Result<u64, &'static str> {
    let Some((ws, dev)) = workspace_device(scope) else {
        return Err("changed");
    };
    let departed = |path: &Path| {
        path.strip_prefix(&ws)
            .ok()
            .and_then(|r| r.iter().next())
            .is_some_and(|dir| unassigned(&ws.join(dir), scope))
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
            repository_folder(project)
                && checkout_of(&c.path, project).as_ref() == Some(project)
                && generated_folder(&c.path)
                && departed(project)
        }),
        // The whole data folder, or one published checkout in it.
        Class::OrphanedBotData => {
            departed(&c.path)
                && (c.path.parent() == Some(ws.as_path())
                    || published.iter().any(|p| p.root == c.path))
        }
        _ => roots(scope, dev)
            .iter()
            .any(|r| c.path.starts_with(r) && c.path != *r),
    };
    if is_symlink(&c.path)
        || c.path.canonicalize().ok().as_deref() != Some(c.path.as_path())
        || !inside
    {
        return Err("changed");
    }
    let deny = Deny::of(scope);
    if deny.refuses(&c.path) {
        return Err("protected");
    }
    if scope.held.as_ref().is_some_and(|h| held_under(&c.path, h)) {
        return Err("in_use");
    }
    // Nothing in it became a checkout (in a temp entry, one another worktree uses), a live file, a mount
    // point or a credential since it was planned.
    let checkout_ok = c.class == Class::Tmp;
    let guard = Guard {
        deny: &deny,
        context: match c.class {
            Class::Tmp => temp_context(&c.path),
            Class::OrphanedBotData => SecretContext::Orphan,
            _ => SecretContext::Cache,
        },
        published,
    };
    let tree = walk(&c.path, dev, Some(guard));
    if let Some(cause) = tree.blocker() {
        return Err(cause);
    }
    if (tree.git && !checkout_ok) || (tree.bare && c.class == Class::OrphanedBotData) {
        return Err("git_checkout");
    }
    if tree.foreign && c.class != Class::FinishedTaskCache {
        return Err("foreign_owner");
    }
    if tree.hardlinked && c.class == Class::MigratedCache {
        return Err("hard_linked");
    }
    let cutoff = match c.class {
        Class::Tmp => scope.now - scope.sweep.tmp_age(),
        Class::OrphanedBotData | Class::MigratedCache => scope.now - ORPHAN_DATA_AGE,
        _ => f64::INFINITY,
    };
    if tree.newest >= cutoff {
        return Err("recent");
    }
    if !still_idle() {
        return Err("in_use");
    }
    let Ok(meta) = c.path.symlink_metadata() else {
        return Err("changed");
    };
    let gone = match bot_user() {
        // A finished task's cache with another user's files in it goes as the task's folder itself does.
        #[cfg(target_os = "linux")]
        Some(bot) if !tree.foreign => pinned::remove(&c.path, &meta, bot)?,
        // remove_dir_all never follows a symlink, even one swapped in meanwhile.
        _ if meta.is_dir() => std::fs::remove_dir_all(&c.path),
        _ => std::fs::remove_file(&c.path),
    };
    Ok(match gone {
        Ok(()) => tree.bytes,
        // Partly removed: what is left is measured.
        Err(_) => tree.bytes.saturating_sub(walk(&c.path, dev, None).bytes),
    })
}

/// Removal on the Docker runner, whose supervisor may write in any folder (CAP_DAC_OVERRIDE) and give files away
/// (CAP_CHOWN), but like anyone without CAP_FOWNER may not take another user's entry out of a sticky folder such as
/// `/tmp`. It takes ownership of the bot user's entry just before unlinking it there. The bot's code can swap names
/// meanwhile, so every entry is opened without following a link and its volume and owner are read from that descriptor.
#[cfg(target_os = "linux")]
mod pinned {
    use super::*;
    use crate::isolation::{open_at, pinned_parent};
    use std::ffi::{CStr, CString};
    use std::fs::{File, Metadata};
    use std::io;
    use std::os::fd::AsRawFd;

    /// Deeper folders stay: each level holds a descriptor open.
    const DEPTH: usize = 256;

    struct Remover {
        me: u32,
        bot: u32,
        dev: u64,
    }

    fn done(result: i32) -> io::Result<()> {
        if result == 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    }

    fn same(a: &Metadata, b: &Metadata) -> bool {
        (a.dev(), a.ino()) == (b.dev(), b.ino())
    }

    fn sticky(folder: &Metadata) -> bool {
        folder.mode() & libc::S_ISVTX != 0
    }

    fn open(parent: &File, name: &CStr, flags: i32) -> io::Result<File> {
        open_at(parent.as_raw_fd(), name, flags)
            .map(File::from)
            .ok_or_else(io::Error::last_os_error)
    }

    fn own(entry: &File, uid: u32, gid: u32) -> io::Result<()> {
        // SAFETY: with an empty path the call acts on the open descriptor alone, whatever its name is now.
        done(unsafe {
            libc::fchownat(
                entry.as_raw_fd(),
                c"".as_ptr(),
                uid,
                gid,
                libc::AT_EMPTY_PATH | libc::AT_SYMLINK_NOFOLLOW,
            )
        })
    }

    fn unlink(parent: &File, name: &CStr, folder: bool) -> io::Result<()> {
        let flags = if folder { libc::AT_REMOVEDIR } else { 0 };
        // SAFETY: name is NUL-terminated and parent is open; unlinkat never follows the last component.
        done(unsafe { libc::unlinkat(parent.as_raw_fd(), name.as_ptr(), flags) })
    }

    impl Remover {
        /// `name` in `parent`, pinned, with what the descriptor says of it; a folder is open for reading.
        fn entry(&self, parent: &File, name: &CStr) -> io::Result<(File, Metadata)> {
            let entry = open(parent, name, libc::O_PATH)?;
            let info = entry.metadata()?;
            if info.dev() != self.dev || !cleanable_owner(info.uid(), self.me, Some(self.bot)) {
                return Err(io::Error::other(
                    "a mount or another user's file is in the way",
                ));
            }
            if info.is_dir() {
                let folder = open(&entry, c".", libc::O_RDONLY | libc::O_DIRECTORY)?;
                return Ok((folder, info));
            }
            Ok((entry, info))
        }

        /// Empty the pinned `folder`, taken first when it is a sticky one of the bot's.
        fn empty(&self, folder: &File, info: &Metadata, depth: usize) -> io::Result<()> {
            if depth == 0 {
                return Err(io::Error::other("nested too deep"));
            }
            if sticky(info) && info.uid() != self.me {
                own(folder, self.me, info.gid())?;
            }
            let listing = format!("/proc/self/fd/{}", folder.as_raw_fd());
            let names = std::fs::read_dir(listing)?
                .map(|e| Ok(CString::new(e?.file_name().as_bytes())?))
                .collect::<io::Result<Vec<_>>>()?;
            for name in names {
                let (entry, info) = self.entry(folder, &name)?;
                let gone = if info.is_dir() {
                    self.empty(&entry, &info, depth - 1)
                } else {
                    Ok(())
                };
                if let Err(e) = gone.and_then(|()| unlink(folder, &name, info.is_dir())) {
                    self.give_back(&entry, &info);
                    return Err(e);
                }
            }
            Ok(())
        }

        /// What stays is its owner's again.
        fn give_back(&self, entry: &File, info: &Metadata) {
            if entry.metadata().is_ok_and(|now| now.uid() != info.uid()) {
                let _ = own(entry, info.uid(), info.gid());
            }
        }
    }

    /// Remove `path`, which `planned` describes. Err: it stays whole, and why. An error inside Ok: the removal stopped
    /// part-way.
    pub(super) fn remove(
        path: &Path,
        planned: &Metadata,
        bot: u32,
    ) -> Result<io::Result<()>, &'static str> {
        let remover = Remover {
            // SAFETY: the call has no preconditions.
            me: unsafe { libc::geteuid() },
            bot,
            dev: planned.dev(),
        };
        let (parent, name) = pinned_parent(path).ok_or("changed")?;
        let parent = File::from(parent);
        let above = parent.metadata().map_err(|_| "changed")?;
        let (entry, info) = remover.entry(&parent, &name).map_err(|_| "changed")?;
        if !same(&info, planned) {
            return Err("changed");
        }
        let take = sticky(&above) && above.uid() != remover.me && info.uid() != remover.me;
        // Taking a file that has another name would take it from whoever uses it there.
        if take && !info.is_dir() && info.nlink() > 1 {
            return Err("hard_linked");
        }
        let gone = (|| {
            if info.is_dir() {
                remover.empty(&entry, &info, DEPTH)?;
            }
            if take {
                own(&entry, remover.me, info.gid())?;
                // From here on the bot cannot rename it, so the name leads to it until it is unlinked.
                if !same(&open(&parent, &name, libc::O_PATH)?.metadata()?, &info) {
                    return Err(io::Error::other("renamed meanwhile"));
                }
            }
            unlink(&parent, &name, info.is_dir())
        })();
        // The bot can have given a file a second name just before it was taken.
        let named = !info.is_dir() && entry.metadata().is_ok_and(|now| now.nlink() > 0);
        if gone.is_err() || named {
            remover.give_back(&entry, &info);
        }
        Ok(gone)
    }
}

/// The users the Docker runner lends to turns (turn_users.rs), within the range the image reserves for them; none
/// where it lends none.
pub(crate) fn lent_to_turns(uid: u32) -> bool {
    if crate::isolation::identity().is_none() || !(10100..=10163).contains(&uid) {
        return false;
    }
    let pool = std::env::var(crate::turn_users::POOL_ENV).unwrap_or_default();
    pool.split_once('-').is_some_and(|(first, last)| {
        first.trim().parse().is_ok_and(|first: u32| first <= uid)
            && last.trim().parse().is_ok_and(|last: u32| uid <= last)
    })
}

/// Every path a process this user can see holds: open files, working folders, programs and mapped files (Linux
/// `/proc`). None elsewhere. On the Docker runner that includes the processes of the bot user and of the users lent to
/// turns, and None when theirs cannot be read: their files are the ones a clean-up would take.
pub fn held_paths() -> Option<HashSet<PathBuf>> {
    let proc = Path::new("/proc");
    if !cfg!(target_os = "linux") || !proc.join("self").exists() {
        return None;
    }
    let mut held = HashSet::new();
    let bot = crate::isolation::identity();
    let mut others: BTreeMap<u32, Vec<PathBuf>> = BTreeMap::new();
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
        let owner = entry.metadata().map_or(0, |m| m.uid());
        if bot.is_some_and(|(bot, _)| owner == bot || lent_to_turns(owner)) {
            others.entry(owner).or_default().push(entry.path());
        } else {
            held_by(&entry.path(), &mut held);
        }
    }
    if let Some((_, gid)) = bot.filter(|_| !others.is_empty()) {
        let Some(theirs) = held_as(others, gid) else {
            crate::util::log_hourly(
                "held_as",
                "Tico runner: cannot tell what the bot's and turn users' processes hold open; nothing they could use is cleaned up",
            );
            return None;
        };
        held.extend(theirs);
    }
    Some(held)
}

/// What the process at `/proc/<pid>` holds, as far as this thread may see.
fn held_by(pid: &Path, held: &mut HashSet<PathBuf>) {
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

/// What `processes`, listed by the user they run as, hold. The kernel shows that to the same user or to
/// CAP_SYS_PTRACE, which the Docker supervisor lacks, so a thread of its own takes each user's file-system identity in
/// turn, reads and ends. None when it could not take one.
#[cfg(target_os = "linux")]
fn held_as(processes: BTreeMap<u32, Vec<PathBuf>>, gid: u32) -> Option<HashSet<PathBuf>> {
    let read = move || {
        let mut held = HashSet::new();
        for (uid, processes) in &processes {
            if !read_as(*uid, gid) {
                return None;
            }
            for process in processes {
                held_by(process, &mut held);
            }
        }
        Some(held)
    };
    let thread = std::thread::Builder::new()
        .name("tico-held".into())
        .spawn(read);
    thread.ok()?.join().ok()?
}

/// Give this thread alone the file-system identity of user `uid` and group `gid`. False when it did not take it.
#[cfg(target_os = "linux")]
fn read_as(uid: u32, gid: u32) -> bool {
    // Changing an identity marks the whole process undumpable, which closes its own /proc entries to it. One switch at
    // a time, or a second would take the first one's mark for how the process was and leave it so.
    static SWITCH: Mutex<()> = Mutex::new(());
    let _one = SWITCH.lock().unwrap_or_else(|e| e.into_inner());
    // SAFETY: setfsuid and setfsgid change this thread alone and take plain numbers, as prctl does here.
    // An invalid id changes nothing and answers with the current one.
    unsafe {
        let dumpable = libc::prctl(libc::PR_GET_DUMPABLE, 0, 0, 0, 0);
        libc::setfsgid(gid);
        libc::setfsuid(uid);
        if dumpable == 1 {
            libc::prctl(libc::PR_SET_DUMPABLE, 1, 0, 0, 0);
        }
        (
            libc::setfsuid(u32::MAX) as u32,
            libc::setfsgid(u32::MAX) as u32,
        ) == (uid, gid)
    }
}

#[cfg(not(target_os = "linux"))]
fn held_as(_processes: BTreeMap<u32, Vec<PathBuf>>, _gid: u32) -> Option<HashSet<PathBuf>> {
    None
}

/// Asks for every path a process holds (`held_paths`; a test's own answer).
pub type Held = Arc<dyn Fn() -> Option<HashSet<PathBuf>> + Send + Sync>;

/// What the clean-up asks again just before each removal: the paths processes hold, and the workspace folders of bots
/// assigned here (`Scope::assigned_dirs`). Neither known: nothing goes.
#[derive(Clone)]
struct Live {
    held: Held,
    assigned: Arc<dyn Fn() -> Option<HashSet<String>> + Send + Sync>,
}

impl Live {
    /// This computer's, as the last assignment answer has it; no bot counts as departed when the workspace is not
    /// one to clean.
    fn here(assigned: Arc<Mutex<Option<HashSet<String>>>>, workspace: &Path) -> Live {
        let workspace_ok = crate::repo_safety::outside_installation(workspace).is_ok();
        Live {
            held: Arc::new(held_paths),
            assigned: Arc::new(move || assigned.lock().unwrap().clone().filter(|_| workspace_ok)),
        }
    }

    fn scope(&self, scope: &Scope) -> Option<Scope> {
        Some(Scope {
            held: Some((self.held)()?),
            assigned_dirs: Some((self.assigned)()?),
            ..scope.clone()
        })
    }
}

/// Bytes, per class, that one clean-up freed, and what it left.
#[derive(Debug, Default, Clone)]
pub struct Tally {
    pub classes: BTreeMap<Class, (u64, u64)>,
    /// How much the workspace volume's free space grew over each class's removals. Other writers on the volume and
    /// files another link keeps make it differ from the sizes in `classes`.
    reclaimed: BTreeMap<Class, u64>,
    blocked: Blocked,
    /// Each volume the clean-up looks at: its name, and its free bytes before and after.
    volumes: Vec<(&'static str, u64, u64)>,
}

impl Tally {
    fn add(&mut self, class: Class, bytes: u64) {
        let e = self.classes.entry(class).or_default();
        e.0 += 1;
        e.1 += bytes;
    }

    fn block(&mut self, class: Class, cause: &'static str, bytes: u64) {
        block(&mut self.blocked, class, cause, bytes);
    }

    fn left(&mut self, blocked: Blocked) {
        for (key, (count, bytes)) in blocked {
            let e = self.blocked.entry(key).or_default();
            e.0 += count;
            e.1 += bytes;
        }
    }

    fn merge(&mut self, other: Tally) {
        for (class, (count, bytes)) in other.classes {
            let e = self.classes.entry(class).or_default();
            e.0 += count;
            e.1 += bytes;
        }
        for (class, bytes) in other.reclaimed {
            *self.reclaimed.entry(class).or_default() += bytes;
        }
        self.left(other.blocked);
    }

    /// One removal's outcome, counted and logged; `before`: the volume's free bytes ahead of it.
    fn settle(
        &mut self,
        c: &Candidate,
        scope: &Scope,
        before: u64,
        done: Result<u64, &'static str>,
    ) {
        match done {
            Ok(freed) if freed > 0 => {
                log(&format!(
                    "Tico runner: disk clean-up removed {} {} ({:.1} MB)",
                    c.class.name(),
                    label(&c.path, scope),
                    freed as f64 / 1e6
                ));
                self.add(c.class, freed);
                self.gained(c.class, &scope.workspace, before);
            }
            Ok(_) => {}
            Err(cause) => self.block(c.class, cause, c.bytes),
        }
    }

    fn gained(&mut self, class: Class, workspace: &Path, before: u64) {
        if let Some((_, after)) = crate::readiness::disk_usage(workspace) {
            *self.reclaimed.entry(class).or_default() += after.saturating_sub(before);
        }
    }

    /// The largest kinds of leftovers and why each stays.
    fn top_blocked(&self) -> Vec<(Class, &'static str, u64, u64)> {
        let mut rows: Vec<_> = self
            .blocked
            .iter()
            .map(|((class, cause), (count, bytes))| (*class, *cause, *count, *bytes))
            .collect();
        rows.sort_by_key(|row| std::cmp::Reverse((row.3, row.2)));
        rows.truncate(MOST_BLOCKED);
        rows
    }
}

/// Free bytes of each volume the clean-up looks at, under the first name it goes by here.
fn volumes(scope: &Scope) -> Vec<(&'static str, PathBuf, u64)> {
    let found = std::iter::once(("workspace", scope.workspace.clone()))
        .chain(scope.home.iter().map(|h| ("home", h.clone())))
        .chain(scope.temps.iter().map(|t| ("tmp", t.clone())))
        .chain(std::iter::once((
            "docker",
            PathBuf::from("/var/lib/docker"),
        )))
        .filter_map(|(name, path)| {
            let dev = path.metadata().ok()?.dev();
            let free = crate::readiness::disk_usage(&path)?.1;
            Some((name, path, dev, free))
        });
    distinct_volumes(found)
}

/// The first of each name and of each device: the server takes four volumes at most, and two temp folders can each be
/// on a volume of their own.
fn distinct_volumes(
    found: impl Iterator<Item = (&'static str, PathBuf, u64, u64)>,
) -> Vec<(&'static str, PathBuf, u64)> {
    let (mut names, mut devices) = (HashSet::new(), HashSet::new());
    found
        .filter(|(name, _, dev, _)| {
            !names.contains(name) && devices.insert(*dev) && names.insert(*name)
        })
        .map(|(name, path, _, free)| (name, path, free))
        .collect()
}

fn volumes_after(before: Vec<(&'static str, PathBuf, u64)>) -> Vec<(&'static str, u64, u64)> {
    before
        .into_iter()
        .filter_map(|(name, path, free)| Some((name, free, crate::readiness::disk_usage(&path)?.1)))
        .collect()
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

    /// The computer slept: look over departed bots' folders again at the next full heartbeat, which reads the
    /// assignments first.
    pub fn woke(&self) {
        *self.last_generated.lock().unwrap() = None;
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
        let live = Live::here(self.assigned_dirs.clone(), &workspace);
        *task = Some(tokio::spawn(async move {
            let (report, more) = match sweep {
                None => migrated(&workspace, keep, live, low, free_now).await,
                Some(Sweep::Low) => {
                    let (report, more) = run(
                        &workspace, keep, live, &client, host, trees, sessions, low, free_now,
                    )
                    .await;
                    (Some(report), more)
                }
                Some(Sweep::Daily) => {
                    let mark = sweep_mark(total);
                    let quiet = Quiet { host, trees };
                    let report =
                        daily_sweep(&workspace, keep, live, quiet, low, mark, free_now).await;
                    (report, false)
                }
            };
            if more {
                me.woke();
            }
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

/// The runner's own files, which no clean-up touches: its state (browser profiles included), its configuration and every
/// subscription profile.
pub fn own_folders(config: &crate::config::Config, state: &Path) -> Vec<PathBuf> {
    let mut keep = vec![
        state.to_path_buf(),
        config.state_dir(),
        config.path.clone(),
        config
            .path
            .parent()
            .unwrap_or(Path::new("."))
            .join("profiles"),
    ];
    keep.extend(
        crate::profiles::configured(&config.data)
            .into_iter()
            .map(|p| p.directory),
    );
    keep
}

/// Before the runner opens its store, which a full disk refuses: with less than START_ROOM free for it, the old temp
/// entries and home package caches the low-disk clean-up removes go now, until that much is free. Without this the
/// runner ends and its supervisor starts it again for as long as the disk is full, as the clean-up itself needs a
/// running runner. Blocking.
pub fn make_room(config: &crate::config::Config, state: &Path) {
    let before = free(state);
    if before >= START_ROOM {
        return;
    }
    let workspace = config.projects_dir();
    let live = Live::here(Arc::default(), &workspace);
    let scope = sweep_scope(
        &workspace,
        resolved(own_folders(config, state)),
        temp_roots(),
        home_dir(),
        (live.held)(),
    );
    let tally = room_from(scope, &|| free(state) >= START_ROOM, &live);
    log(&format!(
        "Tico runner: the disk was almost full at the start ({:.0} MB free); removing old temp entries and package caches freed {:.0} MB",
        before as f64 / 1e6,
        tally.classes.values().map(|v| v.1).sum::<u64>() as f64 / 1e6
    ));
}

/// `clean_sweep` with the temp cutoff of a low disk.
fn room_from(scope: Scope, enough: &dyn Fn() -> bool, live: &Live) -> Tally {
    let scope = Scope {
        sweep: Sweep::Low,
        ..scope
    };
    clean_sweep(&scope, enough, live)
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
/// plans, until `enough`; each logged and counted. What processes hold is read again (`live`) just before each one
/// goes, and none goes when it cannot be.
fn clean_sweep(scope: &Scope, enough: &dyn Fn() -> bool, live: &Live) -> Tally {
    let (planned, blocked) = survey(scope);
    let mut tally = Tally {
        blocked,
        ..Default::default()
    };
    for c in planned {
        if enough() {
            break;
        }
        if !matches!(
            c.class,
            Class::Tmp | Class::HomeCache | Class::OrphanedBotData
        ) {
            continue;
        }
        let Some(held) = (live.held)() else {
            continue;
        };
        let assigned = if c.class == Class::OrphanedBotData {
            let Some(a) = (live.assigned)() else {
                continue;
            };
            Some(a)
        } else {
            scope.assigned_dirs.clone()
        };
        let fresh = Scope {
            held: Some(held),
            assigned_dirs: assigned,
            ..scope.clone()
        };
        let before = free(&scope.workspace);
        tally.settle(&c, scope, before, try_remove(&c, &fresh, &[], || true));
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

/// Whether `dir` is a checkout's own top folder. A `.git` that is a symlink leads who knows where.
fn repository_folder(dir: &Path) -> bool {
    dir.join(".git")
        .symlink_metadata()
        .is_ok_and(|m| m.is_file() || m.is_dir())
}

/// Whether `path` is a folder an install or build filled and fills again, by its name and by what the tool leaves in
/// it. Any package manager's `node_modules` counts, by the manifest beside it.
fn generated_folder(path: &Path) -> bool {
    let file = |p: PathBuf| p.symlink_metadata().is_ok_and(|m| m.is_file());
    let made = match path.file_name().and_then(|s| s.to_str()) {
        Some("node_modules") => file(path.with_file_name("package.json")),
        Some(".next") => file(path.join("BUILD_ID")) && file(path.join("build-manifest.json")),
        Some("target" | ".pytest_cache") => worktrees::cache_tagged(path),
        Some(".venv" | "venv") => file(path.join("pyvenv.cfg")),
        _ => false,
    };
    // Settings a person put in one are no tool's.
    made && std::fs::read_dir(path).is_ok_and(|mut entries| {
        entries.all(|e| e.is_ok_and(|e| !e.file_name().as_encoded_bytes().starts_with(b".env")))
    })
}

/// How far below `bot-*.data` a project with generated folders is looked for.
const PROJECT_DEPTH: usize = 4;

/// Generated folders in the checkouts of `bot-*.data` folders, each with the nearest checkout around it. Never looks
/// inside installed dependencies, a generated folder or a hidden one.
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
            let mut stack = vec![(data, 0, None::<PathBuf>)];
            while let Some((project, depth, above)) = stack.pop() {
                if device(&project) != Some(dev) || deny.refuses(&project) {
                    continue;
                }
                let checkout = if project.join(".git").symlink_metadata().is_ok() {
                    repository_folder(&project).then(|| project.clone())
                } else {
                    above
                };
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
                    } else if !kind.is_dir() {
                        continue;
                    } else if generated_folder(&path) {
                        if let Some(checkout) = checkout.as_ref().filter(|_| eligible) {
                            if device(&path) == Some(dev) {
                                out.push(Candidate {
                                    class: Class::MigratedCache,
                                    path,
                                    checkout: Some(checkout.clone()),
                                    folder: None,
                                    bytes: 0,
                                    newest: e.metadata().map_or(0.0, |m| mtime(&m)),
                                });
                            }
                        }
                    } else if depth < PROJECT_DEPTH
                        && e.file_name() != "node_modules"
                        && !e.file_name().as_encoded_bytes().starts_with(b".")
                    {
                        stack.push((path, depth + 1, checkout.clone()));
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
    out.sort_by(|a, b| a.newest.total_cmp(&b.newest));
    out
}

/// Old generated folders in departed bots' scratch checkouts, whatever the disk has free; its report when it freed
/// anything, and whether there may be more than one pass takes.
async fn migrated(
    workspace: &Path,
    keep: Vec<PathBuf>,
    live: Live,
    low: u64,
    before: u64,
) -> (Option<Value>, bool) {
    if !cfg!(target_os = "linux") {
        return (None, false);
    }
    let scope = sweep_scope(workspace, resolved(keep), vec![], home_dir(), None);
    let was = volumes(&scope);
    let mut tally = Tally::default();
    let more = clear_migrated(&scope, &live, &|| false, &mut tally).await;
    if tally.classes.is_empty() {
        return (None, more);
    }
    tally.volumes = volumes_after(was);
    let after = free(workspace);
    let report = report(&tally, before, after, low, crate::util::epoch_s());
    (Some(report), more)
}

/// Remove departed bots' generated folders, oldest first, until `enough` or MIGRATED_AT_ONCE have gone; whether that
/// limit stopped it.
async fn clear_migrated(
    scope: &Scope,
    live: &Live,
    enough: &(dyn Fn() -> bool + Send + Sync),
    tally: &mut Tally,
) -> bool {
    let (fresh, asked) = (scope.clone(), live.clone());
    let found = crate::util::off_worker(move || {
        let scope = asked.scope(&fresh)?;
        let candidates = migrated_candidates(&scope);
        Some((scope, candidates))
    })
    .await;
    let Some((scope, candidates)) = found else {
        return false;
    };
    let env = crate::env::process_environment();
    let mut gone = 0;
    for candidate in candidates {
        if enough() {
            return false;
        }
        if gone == MIGRATED_AT_ONCE {
            return true;
        }
        let before = free(&scope.workspace);
        let done = if subtree_clear(&candidate, &env).await {
            let (c, original, live) = (candidate.clone(), scope.clone(), live.clone());
            crate::util::off_worker(move || {
                // Scanning a dependency install can take minutes. Recheck the live assignment,
                // open files and shared links after the walk, immediately before removal.
                try_remove(&c, &original, &[], || {
                    live.scope(&original).is_some_and(|fresh| {
                        migrated_candidates(&fresh)
                            .iter()
                            .any(|now| now.path == c.path)
                    })
                })
            })
            .await
        } else {
            Err("unsaved_work")
        };
        gone += usize::from(done.is_ok_and(|freed| freed > 0));
        tally.settle(&candidate, &scope, before, done);
    }
    false
}

/// What keeps a turn out of a departed bot's folder while something in it goes, should the bot come back meanwhile.
#[derive(Clone)]
struct Quiet {
    host: Arc<dyn Host>,
    trees: Arc<Worktrees>,
}

/// A departed bot's checkout and main-lane locks, and its mark that keeps claims from naming it (`Quiet::hold`).
struct Hold<'a> {
    _locks: Box<dyn Send>,
    trees: &'a Worktrees,
    marked: Option<String>,
}

impl Drop for Hold<'_> {
    fn drop(&mut self) {
        if let Some(bot) = &self.marked {
            self.trees.maintaining.lock().unwrap().remove(bot);
        }
    }
}

impl Quiet {
    /// None when a turn or worktree step of the bot has any of it, or a turn runs.
    fn hold(&self, bot: &str) -> Option<Hold<'_>> {
        let locks = self.host.try_locks(bot, "main")?;
        let marked = self
            .trees
            .maintaining
            .lock()
            .unwrap()
            .insert(bot.to_string())
            .then(|| bot.to_string());
        let hold = Hold {
            _locks: locks,
            trees: &self.trees,
            marked,
        };
        self.host.idle(bot, "").then_some(hold)
    }
}

/// A departed bot's data folder with Git checkouts in it.
struct Departed {
    data: Candidate,
    /// Every checkout and bare repository in it, outer ones first.
    repos: Vec<PathBuf>,
}

/// Every folder under `data` with a `.git`, and every bare repository; None when the folder could not be read whole.
fn checkouts_under(data: &Path, dev: u64) -> Option<Vec<PathBuf>> {
    let (mut found, mut stack, mut seen) = (vec![], vec![data.to_path_buf()], 0u64);
    while let Some(dir) = stack.pop() {
        let mut names = HashSet::new();
        for entry in std::fs::read_dir(&dir).ok()? {
            let entry = entry.ok()?;
            seen += 1;
            if seen > WALK_MAX_ENTRIES {
                return None;
            }
            let name = entry.file_name();
            if name == ".git" || BARE_PARTS.iter().any(|part| name == *part) {
                names.insert(name.clone());
            }
            if name != ".git"
                && entry.file_type().ok()?.is_dir()
                && device(&entry.path()) == Some(dev)
            {
                stack.push(entry.path());
            }
        }
        let has = |name: &str| names.contains(std::ffi::OsStr::new(name));
        if has(".git") || BARE_PARTS.iter().all(|part| has(part)) {
            found.push(dir);
        }
    }
    found.sort();
    Some(found)
}

/// Departed bots' data folders holding checkouts, the longest untouched first.
fn departed_with_checkouts(scope: &Scope, tally: &mut Tally) -> Vec<Departed> {
    let Some((ws, dev)) = workspace_device(scope) else {
        return vec![];
    };
    let deny = Deny::of(scope);
    let mut out = vec![];
    for entry in std::fs::read_dir(&ws).into_iter().flatten().flatten() {
        let path = entry.path();
        if !entry.file_type().is_ok_and(|t| t.is_dir())
            || !unassigned(&path, scope)
            || deny.refuses(&path)
        {
            continue;
        }
        let tree = walk(&path, dev, None);
        if !tree.repository() {
            continue;
        }
        let Some(repos) = checkouts_under(&path, dev) else {
            tally.block(Class::OrphanedBotData, "unreadable", tree.bytes);
            continue;
        };
        out.push(Departed {
            data: Candidate {
                class: Class::OrphanedBotData,
                path,
                bytes: tree.bytes,
                newest: tree.newest,
                folder: None,
                checkout: None,
            },
            repos,
        });
    }
    out.sort_by(|a, b| a.data.newest.total_cmp(&b.data.newest));
    out
}

/// Whether a checkout's origin outlives the clean-up: a remote one, or a local repository that is there and not itself
/// in a data folder this clean-up may remove.
fn origin_survives(repo: &Path, url: &str, workspace: &Path) -> bool {
    let local = match url.strip_prefix("file://") {
        Some(path) => path,
        None if url.contains("://") => return true,
        // `host:path`, as SSH takes it.
        None if url.split('/').next().is_some_and(|h| h.contains(':')) => return true,
        None => url,
    };
    let Ok(real) = repo.join(local).canonicalize() else {
        return false;
    };
    real.strip_prefix(workspace)
        .ok()
        .and_then(|rest| rest.iter().next())
        .is_none_or(|top| orphan_data_stem(Path::new(top)).is_none())
}

/// A checkout Git shows holds nothing but what origin has, or why it stays: a Git step unfinished in it, a change,
/// an ignored file that is no build output, a stash, or a commit on any local ref that origin lacks. Any Git failure
/// keeps it.
async fn published(repo: &Path, workspace: &Path, env: &Env) -> Result<Published, &'static str> {
    async fn ask(
        repo: &Path,
        env: &Env,
        args: &[&str],
    ) -> Result<crate::gitrun::Out, &'static str> {
        worktrees::git(repo, env, args, true)
            .await
            .map_err(|_| "git_unreadable")
    }
    if repo.join(".git").symlink_metadata().is_err() {
        return Err("bare_repository");
    }
    let named = ask(
        repo,
        env,
        &[
            "rev-parse",
            "--show-toplevel",
            "--absolute-git-dir",
            "--git-common-dir",
        ],
    )
    .await?;
    let named: Vec<&str> = named.stdout.lines().collect();
    let [top, own, common] = named[..] else {
        return Err("git_unreadable");
    };
    // A folder with a broken `.git` reads as part of the checkout around it.
    if Path::new(top).canonicalize().ok().as_deref() != Some(repo) {
        return Err("git_unreadable");
    }
    let git_dirs: Vec<PathBuf> = [repo.join(own), repo.join(common)]
        .iter()
        .filter_map(|dir| dir.canonicalize().ok())
        .collect();
    if git_dirs.len() != 2 {
        return Err("git_unreadable");
    }
    if git_unfinished(&git_dirs) {
        return Err("locked");
    }
    // `H` alone: a file marked assume-unchanged or skip-worktree hides its changes from `git status`.
    let index = ask(repo, env, &["ls-files", "-v", "-z"]).await?;
    let mut tracked = HashSet::new();
    for entry in index.raw.split(|b| *b == 0).filter(|e| !e.is_empty()) {
        let Some(name) = entry.strip_prefix(b"H ") else {
            return Err("unsaved_work");
        };
        let path = repo.join(std::ffi::OsStr::from_bytes(name));
        for dir in path.ancestors().skip(1).take_while(|dir| *dir != repo) {
            if !tracked.insert(dir.to_path_buf()) {
                break;
            }
        }
        tracked.insert(path);
    }
    let changed = ask(
        repo,
        env,
        &[
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
        ],
    )
    .await?;
    if !changed.raw.is_empty() {
        return Err("unsaved_work");
    }
    let ignored = ask(
        repo,
        env,
        &[
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "-z",
        ],
    )
    .await?;
    if !ignored
        .stdout
        .split('\0')
        .all(|n| n.is_empty() || worktrees::build_file(n))
    {
        return Err("ignored_files");
    }
    let stash = ask(repo, env, &["for-each-ref", "refs/stash"]).await?;
    if !stash.raw.is_empty() {
        return Err("stash");
    }
    let origin = worktrees::git(repo, env, &["remote", "get-url", "origin"], true).await;
    if !origin.is_ok_and(|o| origin_survives(repo, o.stdout.trim(), workspace)) {
        return Err("unpushed");
    }
    let ahead = ask(
        repo,
        env,
        &[
            "rev-list",
            "--count",
            "--exclude=refs/remotes/origin/*",
            "--all",
            "--not",
            crate::worktrees::NOT_A_BACKUP,
            "--remotes=origin",
        ],
    )
    .await?;
    if ahead.stdout.trim() != "0" {
        return Err("unpushed");
    }
    Ok(Published {
        root: repo.to_path_buf(),
        git_dirs,
        tracked,
    })
}

/// Departed bots' data folders with checkouts in them, until `enough`. Each checkout is asked about on its own: when
/// origin has everything in all of them the whole folder goes, otherwise those that are published go and the rest
/// stays. A checkout that stays keeps every one inside it, and one that borrows objects from another
/// (`git clone --reference`) keeps them all. Goes before `survey`, which judges a folder with no repository left.
async fn orphan_checkouts(
    scope: &Scope,
    live: &Live,
    env: &Env,
    quiet: Option<&Quiet>,
    enough: &(dyn Fn() -> bool + Send + Sync),
    tally: &mut Tally,
) {
    let (fresh, asked) = (scope.clone(), live.clone());
    let found = crate::util::off_worker(move || {
        let scope = asked.scope(&fresh)?;
        let mut tally = Tally::default();
        let found = departed_with_checkouts(&scope, &mut tally);
        Some((scope, found, tally.blocked))
    })
    .await;
    let Some((scope, found, blocked)) = found else {
        return;
    };
    tally.left(blocked);
    let Some((ws, dev)) = workspace_device(&scope) else {
        return;
    };
    for Departed { data, repos } in found {
        if enough() {
            break;
        }
        let bot = orphan_data_stem(&data.path)
            .and_then(|stem| stem.split_once('-'))
            .map_or("", |(_, bot)| bot);
        let _hold = match quiet {
            Some(q) => {
                let hold = q.hold(bot);
                if hold.is_none() {
                    tally.block(data.class, "in_use", data.bytes);
                    continue;
                }
                hold
            }
            None => None,
        };
        let (mut clear, mut borrows) = (vec![], false);
        let mut kept = vec![];
        for repo in &repos {
            match published(repo, &ws, env).await {
                Ok(p) => clear.push(p),
                Err(cause) => {
                    borrows |= repo
                        .join(".git/objects/info/alternates")
                        .symlink_metadata()
                        .is_ok()
                        || repo
                            .join("objects/info/alternates")
                            .symlink_metadata()
                            .is_ok();
                    kept.push((repo.clone(), cause));
                }
            }
        }
        let clear = Arc::new(clear);
        let mut whole = None;
        if kept.is_empty() {
            let before = free(&scope.workspace);
            let done = remove_published(&data, &data.path, &clear, &scope, live).await;
            let Err(cause) = done else {
                tally.settle(&data, &scope, before, done);
                continue;
            };
            whole = Some(cause);
        }
        // What sits in a checkout that stays is part of its work, and of its size.
        let in_kept = |root: &Path| kept.iter().any(|(k, _)| k != root && root.starts_with(k));
        for (repo, cause) in &kept {
            if in_kept(repo) {
                continue;
            }
            let root = repo.clone();
            let bytes = crate::util::off_worker(move || walk(&root, dev, None).bytes).await;
            tally.block(data.class, cause, bytes);
        }
        if borrows {
            continue;
        }
        for repo in clear.iter() {
            // Or an outer checkout took it along.
            if in_kept(&repo.root) || repo.root.symlink_metadata().is_err() {
                continue;
            }
            let root = repo.root.clone();
            let bytes = crate::util::off_worker(move || walk(&root, dev, None).bytes).await;
            let c = Candidate {
                path: repo.root.clone(),
                bytes,
                ..data.clone()
            };
            let before = free(&scope.workspace);
            let done = remove_published(&c, &data.path, &clear, &scope, live).await;
            if done.is_ok() || whole.is_none() {
                tally.settle(&c, &scope, before, done);
            }
        }
        if let Some(cause) = whole {
            let path = data.path.clone();
            let left = crate::util::off_worker(move || walk(&path, dev, None)).await;
            // A folder with no repository left in it is `survey`'s to judge and count.
            if left.repository() {
                tally.block(data.class, cause, left.bytes);
            }
        }
    }
}

/// Remove a departed bot's folder, or one checkout in it, unless the bot is back, a process has something in its data
/// open, or a Git step began in one of its checkouts since they were asked about.
async fn remove_published(
    c: &Candidate,
    data: &Path,
    clear: &Arc<Vec<Published>>,
    scope: &Scope,
    live: &Live,
) -> Result<u64, &'static str> {
    let (c, data, clear) = (c.clone(), data.to_path_buf(), clear.clone());
    let (scope, live) = (scope.clone(), live.clone());
    crate::util::off_worker(move || {
        try_remove(&c, &scope, &clear, || {
            live.scope(&scope)
                .is_some_and(|now| unassigned(&data, &now))
                && !clear
                    .iter()
                    .filter(|p| p.root.starts_with(&c.path))
                    .any(|p| git_unfinished(&p.git_dirs))
        })
    })
    .await
}

/// The daily sweep of old temp entries, orphaned bot `.data` folders and home package caches while the volume is
/// below `mark`; its report when it freed anything (an empty one would hide the last real clean-up).
async fn daily_sweep(
    workspace: &Path,
    keep: Vec<PathBuf>,
    live: Live,
    quiet: Quiet,
    low: u64,
    mark: u64,
    before: u64,
) -> Option<Value> {
    let held = tokio::task::spawn_blocking(held_paths).await.ok().flatten();
    let mut scope = sweep_scope(workspace, resolved(keep), temp_roots(), home_dir(), held);
    scope.assigned_dirs = (live.assigned)();
    let was = volumes(&scope);
    let ws = workspace.to_path_buf();
    let enough = move || free(&ws) >= mark;
    let env = crate::env::process_environment();
    let mut tally = Tally::default();
    orphan_checkouts(&scope, &live, &env, Some(&quiet), &enough, &mut tally).await;
    let swept = {
        let (scope, live) = (scope.clone(), live.clone());
        tokio::task::spawn_blocking(move || clean_sweep(&scope, &enough, &live))
            .await
            .unwrap_or_default()
    };
    tally.merge(swept);
    if tally.classes.is_empty() {
        return None;
    }
    tally.volumes = volumes_after(was);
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

/// One clean-up; its report, and whether departed bots' generated folders are left for the next heartbeat.
#[allow(clippy::too_many_arguments)] // Each comes from a different owner in `check`, its only caller.
async fn run(
    workspace: &Path,
    keep: Vec<PathBuf>,
    live: Live,
    client: &Client,
    host: Arc<dyn Host>,
    trees: Arc<Worktrees>,
    sessions: Option<Arc<dyn Sessions>>,
    low: u64,
    before: u64,
) -> (Value, bool) {
    log(&format!(
        "Tico runner: disk low ({:.1} GB free, mark {:.1} GB); cleaning up what is safe to remove",
        before as f64 / GB,
        low as f64 / GB
    ));
    let target = low.saturating_add(HEADROOM);
    let enough = || free(workspace) >= target;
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
    let workspace_ok = crate::repo_safety::outside_installation(workspace).is_ok();
    let scope = Scope {
        workspace: workspace.to_path_buf(),
        folders: folders.filter(|_| workspace_ok),
        temps: temp_roots(),
        held: tokio::task::spawn_blocking(held_paths).await.ok().flatten(),
        keep: resolved(keep),
        home: home_dir(),
        now: crate::util::epoch_s(),
        sweep: Sweep::Low,
        assigned_dirs: (live.assigned)(),
    };
    let was = volumes(&scope);
    let env = crate::env::process_environment();
    let mut tally = Tally::default();
    // What departed bots left goes before the caches the bots still here build from.
    if let Some(sessions) = &sessions {
        moved_sessions(sessions.as_ref(), &enough, &scope, &mut tally).await;
    }
    let quiet = Quiet {
        host: host.clone(),
        trees: trees.clone(),
    };
    orphan_checkouts(&scope, &live, &env, Some(&quiet), &enough, &mut tally).await;
    let more = clear_migrated(&scope, &live, &enough, &mut tally).await;
    let (planned, blocked) = {
        let s = scope.clone();
        tokio::task::spawn_blocking(move || survey(&s))
            .await
            .unwrap_or_default()
    };
    tally.left(blocked);
    for c in planned {
        if enough() {
            break;
        }
        let folder = c
            .folder
            .as_ref()
            .and_then(|f| scope.folders.as_ref().and_then(|m| m.get(f)));
        let held = match folder {
            Some(f) => match hold_folder(f, workspace, &host, &trees) {
                Some(h) => Some(h),
                None => {
                    tally.block(c.class, "in_use", c.bytes);
                    continue;
                }
            },
            None if c.folder.is_some() => continue,
            None => None,
        };
        let ahead = free(workspace);
        let done = if git_clear(&c, &env).await {
            let (mut s, cand, h, live) = (scope.clone(), c.clone(), host.clone(), live.clone());
            let owners = folder.map(|f| f.owners.clone()).unwrap_or_default();
            // Git took a while: a turn that started meanwhile (a claim already on its way) keeps the folder.
            tokio::task::spawn_blocking(move || {
                if !owners_free(&owners, h.as_ref()) {
                    return Err("in_use");
                }
                // A temp entry, home cache or orphaned bot `.data` goes only if no process holds anything under it
                // now, not only at planning: a build or reassigned bot may have opened it since.
                if matches!(
                    cand.class,
                    Class::Tmp | Class::HomeCache | Class::OrphanedBotData
                ) {
                    s.held = Some((live.held)().ok_or("in_use")?);
                }
                if cand.class == Class::OrphanedBotData {
                    s.assigned_dirs = Some((live.assigned)().ok_or("in_use")?);
                }
                try_remove(&cand, &s, &[], || true)
            })
            .await
            .unwrap_or(Err("changed"))
        } else {
            Err("unsaved_work")
        };
        if let Some((guards, task_locks, marked)) = held {
            for b in &marked {
                trees.maintaining.lock().unwrap().remove(b);
            }
            drop(task_locks);
            drop(guards);
        }
        tally.settle(&c, &scope, ahead, done);
    }
    if !enough() {
        git_maintenance(workspace, host.repositories(), &env, &mut tally).await;
    }
    if !enough() {
        docker_build_cache_prune(&Builder::here(), workspace, &env, &mut tally).await;
    }
    if let Some(sessions) = sessions {
        idle_sessions(sessions.as_ref(), &enough, &scope, &mut tally).await;
    }
    tally.volumes = volumes_after(was);
    let after = free(workspace);
    let freed: u64 = tally.classes.values().map(|v| v.1).sum();
    let still_low = after < low;
    let left: Vec<String> = tally
        .top_blocked()
        .iter()
        .map(|(class, cause, count, bytes)| {
            format!(
                "{count} {} ({cause}, {:.1} GB)",
                class.name(),
                *bytes as f64 / GB
            )
        })
        .collect();
    crate::util::diagnostic(&format!(
        "Tico runner: disk clean-up freed {:.1} GB ({:.1} GB free now){}{}",
        freed as f64 / GB,
        after as f64 / GB,
        if still_low {
            "; still low: what is left is not safe for the computer to remove (docs/worktrees.md#low-disk)"
        } else {
            ""
        },
        if still_low && !left.is_empty() {
            format!("; kept {}", left.join(", "))
        } else {
            String::new()
        }
    ));
    (
        report(&tally, before, after, low, crate::util::epoch_s()),
        more,
    )
}

/// Session worktrees bots no longer assigned here left (`Sessions::evict_departed`), each counted in the report.
async fn moved_sessions(
    sessions: &dyn Sessions,
    enough: &(dyn Fn() -> bool + Send + Sync),
    scope: &Scope,
    tally: &mut Tally,
) {
    if enough() {
        return;
    }
    let before = free(&scope.workspace);
    let moved = sessions.evict_departed(enough).await;
    for (_, bytes) in &moved.gone {
        tally.add(Class::MovedSession, *bytes);
    }
    if !moved.gone.is_empty() {
        tally.gained(Class::MovedSession, &scope.workspace, before);
    }
    for (cause, bytes) in moved.kept {
        tally.block(Class::MovedSession, cause, bytes);
    }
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
    let before = free(&scope.workspace);
    let gone = sessions.evict_idle(enough).await;
    for (path, bytes) in &gone {
        log(&format!(
            "Tico runner: disk clean-up removed {} {} ({:.1} MB)",
            Class::IdleSession.name(),
            label(path, scope),
            *bytes as f64 / 1e6
        ));
        tally.add(Class::IdleSession, *bytes);
    }
    if !gone.is_empty() {
        tally.gained(Class::IdleSession, &scope.workspace, before);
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
            *tally.reclaimed.entry(Class::Git).or_default() += gained;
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

/// The Docker builder a prune would empty.
struct Builder {
    program: String,
    socket: PathBuf,
    /// Its cache is Tico's alone: the computer is a cloud machine Tico manages (cloud_machine.rs). On anyone's own
    /// computer the daemon also holds the cache of their other projects, which a prune cannot tell apart.
    dedicated: bool,
}

impl Builder {
    fn here() -> Builder {
        Builder {
            program: "docker".into(),
            socket: DOCKER_SOCKET.into(),
            dedicated: crate::cloud_machine::detected(),
        }
    }
}

/// Run a bounded, best-effort prune command; returns stdout on success, None if missing, failed or timed out.
async fn run_docker_prune(
    program: &str,
    args: &[&str],
    env: &Env,
    socket: &Path,
    timeout: Duration,
) -> Option<String> {
    let mut cmd = tokio::process::Command::new(program);
    cmd.args(args)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .env_clear()
        .envs(env)
        // This computer's own daemon and its default builder, whatever Docker context or remote builder is selected.
        .env("DOCKER_HOST", format!("unix://{}", socket.display()))
        .env("BUILDX_BUILDER", "default")
        .env_remove("DOCKER_CONTEXT")
        .kill_on_drop(true);
    if let Ok(val) = std::env::var("DOCKER_CONFIG") {
        cmd.env("DOCKER_CONFIG", val);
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

/// Best-effort prune of build cache unused for an hour under the low mark, on a builder that is Tico's alone. Never
/// touches containers, volumes or images, and never fails the clean-up if `docker` is missing, permission-denied,
/// unavailable or times out.
async fn docker_build_cache_prune(
    builder: &Builder,
    workspace: &Path,
    env: &Env,
    tally: &mut Tally,
) {
    if !builder.dedicated {
        if builder.socket.symlink_metadata().is_ok() {
            tally.block(Class::DockerBuildCache, "shared_builder", 0);
        }
        return;
    }
    let before = free(workspace);
    let Some(stdout) = run_docker_prune(
        &builder.program,
        DOCKER_PRUNE,
        env,
        &builder.socket,
        DOCKER_PRUNE_TIMEOUT,
    )
    .await
    else {
        return;
    };
    let gained = free(workspace).saturating_sub(before);
    let reported = docker_reclaimed_line(&stdout);
    if gained > 0 {
        tally.add(Class::DockerBuildCache, gained);
        *tally.reclaimed.entry(Class::DockerBuildCache).or_default() += gained;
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
        .map(|(c, (n, b))| {
            let mut row = json!({"kind": c.name(), "count": n, "bytes": b});
            if let Some(reclaimed) = tally.reclaimed.get(c) {
                row["reclaimed_bytes"] = json!(reclaimed);
            }
            row
        })
        .collect();
    let mut report = json!({
        "at": crate::util::iso(&json!(at.floor())),
        "free_before_bytes": before,
        "free_after_bytes": after,
        "low_bytes": low,
        "freed_bytes": tally.classes.values().map(|v| v.1).sum::<u64>(),
        "classes": classes,
        "still_low": after < low,
    });
    if !tally.volumes.is_empty() {
        report["volumes"] = tally
            .volumes
            .iter()
            .map(|(name, before, after)| {
                json!({"name": name, "free_before_bytes": before, "free_after_bytes": after})
            })
            .collect();
    }
    if !tally.blocked.is_empty() {
        report["blocked"] = tally
            .top_blocked()
            .iter()
            .map(|(class, cause, count, bytes)| {
                json!({"kind": class.name(), "cause": cause, "count": count, "bytes": bytes})
            })
            .collect();
    }
    report
}

/// The report as a server from before `readiness_disk_cleanup_details` takes it: an unknown field would have it
/// refuse the whole clean-up.
pub fn without_details(mut report: Value) -> Value {
    if let Some(fields) = report.as_object_mut() {
        fields.remove("volumes");
        fields.remove("blocked");
    }
    for class in report["classes"].as_array_mut().into_iter().flatten() {
        if let Some(fields) = class.as_object_mut() {
            fields.remove("reclaimed_bytes");
        }
    }
    report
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
        fn evict_departed<'a>(
            &'a self,
            _enough: &'a (dyn Fn() -> bool + Send + Sync),
        ) -> std::pin::Pin<Box<dyn std::future::Future<Output = Moved> + Send + 'a>> {
            Box::pin(async { Moved::default() })
        }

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
        // The measured gain is this computer's own volume's, which the made-up sizes say nothing about.
        let r = without_details(report(&tally, 1, 2, 30, 0.0));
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
        let unknown = Live {
            held: Arc::new(|| None),
            ..live(&[], &[])
        };
        // Enough free already: nothing goes.
        assert!(clean_sweep(&sweep, &|| true, &live(&[], &[]))
            .classes
            .is_empty());
        assert!(caches.iter().all(|c| c.exists()) && old.exists());
        // What processes hold is read again before each removal: unreadable then, nothing goes; a cache a build
        // opened after planning stays while the others go.
        assert!(clean_sweep(&sweep, &|| false, &unknown).classes.is_empty());
        assert!(caches.iter().all(|c| c.exists()) && old.exists());
        let opened = caches[2].join("index.crates.io-1/serde-1.0.crate");
        let late = clean_sweep(&sweep, &|| false, &live(&[&opened], &[]));
        assert_eq!(late.classes[&Class::HomeCache].0, 2);
        assert_eq!(late.classes[&Class::Tmp].0, 1);
        assert!(opened.exists() && !caches[0].exists() && !caches[1].exists() && !old.exists());
        home_caches_filled(&home);
        let tally = clean_sweep(&sweep, &|| false, &live(&[], &[]));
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

    #[test]
    fn a_start_on_a_full_disk_frees_only_as_much_as_it_needs() {
        let (_g, root) = temp("start-room");
        let s = scope(&root);
        let old = root.join("tmp/old-build");
        file(&old.join("big"), 4096);
        age_tree(&old, 5.0 * 3600.0); // past the low disk's cutoff, not the daily one
        let caches = home_caches_filled(&root.join("home"));
        let start = || {
            sweep_scope(
                &s.workspace,
                s.keep.clone(),
                s.temps.clone(),
                s.home.clone(),
                Some(HashSet::new()),
            )
        };
        room_from(start(), &|| !old.exists(), &live(&[], &[]));
        assert!(!old.exists() && caches.iter().all(|c| c.exists()));
        room_from(start(), &|| false, &live(&[], &[]));
        assert!(caches.iter().all(|c| !c.exists()));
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
        let tally = clean_sweep(&sweep, &|| false, &live(&[], &[]));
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
        let tally = clean_sweep(&s, &|| false, &live(&[], &[]));
        assert_eq!(tally.classes[&Class::Tmp].0, 2);
        assert!(clones.iter().all(|p| !p.exists()));
    }

    #[test]
    fn a_scratch_checkouts_credential_source_in_any_language_goes_and_its_data_stays() {
        let (_g, root) = temp("source-names");
        let s = scope(&root);
        let entry = root.join("tmp/qa-1");
        let repo = entry.join("repo");
        file(&repo.join(".git/HEAD"), 10);
        for ext in [
            "tsx", "jsx", "js", "mjs", "cjs", "d.ts", "js.map", "go", "java", "rb", "css", "html",
            "svelte", "vue", "swift", "c", "h", "cpp", "proto",
        ] {
            file(&repo.join(format!("src/credentials.{ext}")), 64);
            file(&repo.join(format!("src/credentials/form.{ext}")), 64);
        }
        age_tree(&entry, 2.0 * TMP_AGE);
        let c = plan(&s).into_iter().find(|c| c.path == entry).unwrap();
        for rel in [
            "src/credentials.json",
            "src/credentials.yaml",
            "src/credentials.yml",
            "src/credentials.toml",
            "src/credentials.env",
            "src/credentials.txt",
            "src/credentials.key",
            "src/credentials.pem",
            "src/credentials.js.json",
            "src/credentials.sh",
            "src/credentials.sql",
            "src/other/credentials",
            "src/.credentials.json",
            "src/auth.json",
            "src/credentials/.env",
            "src/credentials/server.key",
            "src/credentials/api-token.txt",
            "src/credentials/settings.json",
        ] {
            let extra = repo.join(rel);
            file(&extra, 64);
            age_tree(&entry, 2.0 * TMP_AGE);
            assert!(plan(&s).iter().all(|c| c.path != entry), "{rel}");
            assert_eq!(
                try_remove(&c, &s, &[], || true),
                Err("credential_name"),
                "{rel}"
            );
            std::fs::remove_file(extra).unwrap();
        }
        age_tree(&entry, 2.0 * TMP_AGE);
        assert!(remove(&c, &s) > 0);
        assert!(!entry.exists());
    }

    /// `extras`, each alone, keep the temp entry that otherwise goes.
    fn assert_only_these_keep(s: &Scope, entry: &Path, extras: &[&str]) {
        age_tree(entry, 2.0 * TMP_AGE);
        let c = plan(s).into_iter().find(|c| c.path == entry).unwrap();
        for rel in extras {
            let extra = entry.join(rel);
            let was = std::fs::read(&extra).ok();
            write(&extra, "secret");
            age_tree(entry, 2.0 * TMP_AGE);
            assert!(plan(s).iter().all(|c| c.path != entry), "{rel}");
            assert_eq!(
                try_remove(&c, s, &[], || true),
                Err("credential_name"),
                "{rel}"
            );
            match was {
                Some(bytes) => std::fs::write(&extra, bytes).unwrap(),
                None => std::fs::remove_file(&extra).unwrap(),
            }
        }
        age_tree(entry, 2.0 * TMP_AGE);
        assert!(remove(&c, s) > 0);
        assert!(!entry.exists());
    }

    #[test]
    fn build_outputs_and_bundler_caches_named_for_tokens_do_not_keep_a_temp_entry() {
        let (_g, root) = temp("build-names");
        let s = scope(&root);
        let entry = root.join("tmp/build-1");
        for rel in [
            "obj/tokenizer.o",
            "obj/libtoken.so",
            "obj/libtoken.a",
            "obj/tokenizer.wasm",
            "obj/token.node",
            "obj/token.pyc",
            "obj/token.pyo",
            "obj/token.d.ts",
            "obj/token.js.map",
            "node_modules/.vite/deps/credentials.js",
            "node_modules/.vite/deps/js-tokens.mjs",
            "node_modules/.cache/babel/token.js",
        ] {
            file(&entry.join(rel), 64);
        }
        assert_only_these_keep(
            &s,
            &entry,
            &[
                "obj/api-token.txt",
                "obj/server.key",
                "node_modules/.cache/credentials.json",
                "node_modules/.cache/auth.json",
                "node_modules/.cache/api-token.txt",
                "node_modules/.vite/server.key",
                "node_modules/.vite/server.pem",
                "node_modules/.other/credentials.js",
            ],
        );
    }

    #[test]
    fn an_unpacked_crate_in_the_temp_folder_goes_unless_a_file_differs_from_its_list() {
        let (_g, root) = temp("temp-crate");
        let s = scope(&root);
        let entry = root.join("tmp/vendor");
        let krate = entry.join("acme-auth-1.0.0");
        let files = [
            "src/token.rs",
            "src/credentials.rs",
            "src/credentials/token.rs",
            "tests/auth.json",
            "tests/server.pem",
        ];
        let listed: serde_json::Map<String, Value> = files
            .iter()
            .map(|rel| {
                write(&krate.join(rel), rel);
                (rel.to_string(), json!(hex::encode(Sha256::digest(rel))))
            })
            .collect();
        write(
            &krate.join(".cargo-checksum.json"),
            &json!({"files": listed, "package": null}).to_string(),
        );
        assert_only_these_keep(
            &s,
            &entry,
            &[
                // Changed since it was unpacked.
                "acme-auth-1.0.0/tests/auth.json",
                "acme-auth-1.0.0/tests/server.pem",
                // Not in the list, or beside the crate.
                "acme-auth-1.0.0/src/credentials/extra.rs",
                "acme-auth-1.0.0/credentials.json",
                "acme-auth-1.0.0/id_ed25519",
                "acme-auth-1.0.0/.credentials.json",
                "server.key",
            ],
        );
    }

    #[test]
    fn a_large_environments_installed_files_are_all_looked_up() {
        let (_g, root) = temp("large-venv");
        let s = scope(&root);
        let entry = root.join("tmp/old-venv");
        let site = entry.join("lib/python3.15/site-packages");
        // More entries than one short look takes, whatever order the folder lists them in.
        for i in 0..1500 {
            let name = format!("pkg{i}");
            write(&site.join(format!("{name}/tokens.py")), "");
            wheel_record(&site, &name, &format!("{name}/tokens.py,,\n"));
        }
        file(&site.join("pkg0/credentials/base.py"), 4096);
        wheel_record(
            &site,
            "pkg0",
            "pkg0/tokens.py,,\npkg0/credentials/base.py,,\n",
        );
        assert_only_these_keep(
            &s,
            &entry,
            &[
                "lib/python3.15/site-packages/pkg7/api-token.txt",
                "lib/python3.15/site-packages/pkg7/credentials.json",
            ],
        );
    }

    #[test]
    fn a_walk_reads_an_environments_file_lists_once() {
        let (_g, root) = temp("wheel-once");
        let site = root.join("site-packages");
        wheel_record(&site, "pkg", "pkg/tokens.py,,\n../bin/token,,\n");
        let wheels = WheelFiles::default();
        let listed = |rel: &str| wheels.installed(&site, &site.join(rel), false);
        assert!(listed("pkg/tokens.py") && !listed("pkg/token.txt") && !listed("../bin/token"));
        std::fs::remove_dir_all(site.join("pkg-1.0.dist-info")).unwrap();
        assert!(listed("pkg/tokens.py"));
        assert!(!WheelFiles::default().installed(&site, &site.join("pkg/tokens.py"), false));
    }

    #[test]
    fn a_blocked_temp_entry_is_logged_with_the_name_in_it_that_keeps_it() {
        let (_g, root) = temp("blocked-name");
        let s = scope(&root);
        let entry = root.join("tmp/build-1");
        write(&entry.join("deep/api-token.txt"), "hunter2");
        write(&root.join("tmp/server.key"), "hunter2");
        let deny = Deny::of(&s);
        let found = |path: &Path| {
            let guard = Guard {
                deny: &deny,
                context: SecretContext::Temp,
                published: &[],
            };
            walk(path, device(path).unwrap(), Some(guard)).secret
        };
        assert_eq!(found(&entry), Some("deep/api-token.txt".into()));
        assert_eq!(
            found(&root.join("tmp/server.key")),
            Some("server.key".into())
        );
        let line = blocked_temp_line(&[
            (
                9,
                "build-1".into(),
                "credential_name",
                Some("a\nb.key".into()),
            ),
            (1, "live".into(), "in_use", None),
        ]);
        assert!(line
            .ends_with(r#"[[9,"build-1","credential_name","a\nb.key"],[1,"live","in_use",null]]"#));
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
        let tally = clean_sweep(&s, &|| false, &live(&[], &[]));
        assert_eq!(tally.classes[&Class::Tmp].0, 2);
        assert!(!entry.exists() && !venv.exists());
    }

    #[test]
    fn disposable_profiles_recheck_age_holds_and_credentials() {
        use std::os::unix::fs::symlink;
        let (_g, root) = temp("temp-automation");
        let mut s = scope(&root);
        for name in [
            "playwright_chromiumdev_profile-abc123",
            "puppeteer_dev_chrome_profile-test",
        ] {
            let path = root.join("tmp").join(name);
            for rel in [
                "Local State",
                "Default/Cookies",
                "Default/Cookies-journal",
                "Default/Network/Cookies-wal",
                "Default/Login Data",
                "Default/Login Data-journal",
                "Default/Trust Tokens",
                "Default/Trust Tokens-journal",
                "Default/Network/Trust Tokens",
                "Default/Network/Trust Tokens-journal",
                "Default/Network/Trust Tokens-wal",
                "Default/Network/Trust Tokens-shm",
                "Default/Private State Tokens",
                "Default/Private State Tokens-journal",
                "Default/Network/Private State Tokens",
                "Default/Network/Private State Tokens-wal",
                "Default/Network/Private State Tokens-shm",
                "Profile 1/Login Data",
                "Profile 1/Network/Cookies",
                "Profile 12/Private State Tokens",
                "Profile 12/Network/Private State Tokens-journal",
            ] {
                file(&path.join(rel), 4096);
            }
            let planned = |s: &Scope| plan(s).into_iter().find(|c| c.path == path);
            assert!(planned(&s).is_none());
            age_tree(&path, 2.0 * TMP_AGE);
            let c = planned(&s).unwrap();
            let held = path.join("Default/Cookies");
            if std::env::var_os("TICO_STICKY_PROOF").is_some() {
                use std::os::unix::fs::chown;
                for foreign in [0, 10004, 10100] {
                    chown(&held, Some(foreign), None).unwrap();
                    assert!(planned(&s).is_none(), "{foreign}");
                    assert_eq!(try_remove(&c, &s, &[], || true), Err("foreign_owner"));
                }
                // The bot user's own file does not keep the profile.
                chown(&held, Some(10003), None).unwrap();
                assert!(planned(&s).is_some());
                chown(&held, Some(10002), None).unwrap();
            }
            s.held.as_mut().unwrap().insert(held.clone());
            assert!(planned(&s).is_none());
            assert_eq!(remove(&c, &s), 0);
            s.held.as_mut().unwrap().clear();
            s.keep.push(held);
            assert!(planned(&s).is_none());
            assert_eq!(remove(&c, &s), 0);
            s.keep.pop();
            for rel in [
                "auth.json",
                ".ssh",
                "id_ed25519",
                "client.pem",
                "private.key",
                "Default/Network/Trust Tokens-backup",
                "other/Trust Tokens",
                "Private State Tokens",
                "Default/Private State Tokens-backup",
                "Default/Network/Extra/Private State Tokens",
                "Profile /Cookies",
                "Profile 1a/Cookies",
                "Profile 1/auth.json",
                "Profile 1/Network/api-token.txt",
                "link",
            ] {
                let extra = path.join(rel);
                if rel == "link" {
                    symlink(root.join("home/.ssh"), &extra).unwrap();
                } else {
                    file(&extra, 4096);
                }
                age_tree(&path, 2.0 * TMP_AGE);
                assert!(planned(&s).is_none(), "{rel}");
                assert_eq!(
                    try_remove(&c, &s, &[], || true),
                    Err("credential_name"),
                    "{rel}"
                );
                std::fs::remove_file(extra).unwrap();
            }
            assert_eq!(remove(&c, &s), 0);
            age_tree(&path, 2.0 * TMP_AGE);
            assert!(remove(&c, &s) > 0);
            assert!(!path.exists());
        }
    }

    #[test]
    fn only_the_runners_and_its_bot_users_files_may_go() {
        let goes = |bot, owner| cleanable_owner(owner, 10002, bot);
        // Without a bot user of its own (a Mac, a plain Linux computer) only the runner's own files.
        assert!(goes(None, 10002) && !goes(None, 10003) && !goes(None, 0));
        assert!(goes(Some(10003), 10002) && goes(Some(10003), 10003));
        for other in [0, 1, 1000, 10001, 10004, 10100, 10163, 65534] {
            assert!(!goes(Some(10003), other), "{other}");
        }
    }

    /// Run by hand on Linux as user 10002 with CAP_CHOWN and CAP_DAC_OVERRIDE alone (TICO_STICKY_PROOF): only then
    /// can files belong to other users, and only without CAP_FOWNER does a sticky folder keep them.
    #[cfg(target_os = "linux")]
    #[test]
    fn the_docker_supervisor_takes_the_bot_users_leftovers_and_no_one_elses() {
        use std::os::unix::fs::{chown, lchown, symlink, PermissionsExt};
        if std::env::var_os("TICO_STICKY_PROOF").is_none() {
            return;
        }
        let status = std::fs::read_to_string("/proc/self/status").unwrap();
        let caps = status.lines().find_map(|l| l.strip_prefix("CapEff:"));
        let caps = u64::from_str_radix(caps.unwrap().trim(), 16).unwrap();
        assert_eq!(unsafe { libc::geteuid() }, 10002);
        assert_eq!(caps & (1 << 3), 0, "CAP_FOWNER hides what this is about");
        assert_eq!(bot_user(), Some(10003));
        println!("supervisor uid=10002 CapEff={caps:x} bot uid=10003");

        fn give(path: &Path, uid: u32) {
            if path.symlink_metadata().unwrap().is_dir() {
                for entry in std::fs::read_dir(path).unwrap().flatten() {
                    give(&entry.path(), uid);
                }
            }
            lchown(path, Some(uid), Some(uid)).unwrap();
        }
        let owner = |path: &Path| path.symlink_metadata().unwrap().uid();
        let (_g, root) = temp("bot-user");
        let shared = Path::new("/tmp");
        let above = shared.metadata().unwrap();
        assert_eq!((above.uid(), above.mode() & 0o1000), (0, 0o1000));
        let s = Scope {
            temps: vec![shared.to_path_buf()],
            assigned_dirs: Some(HashSet::new()),
            // Everything made here, links included, is old by then.
            now: crate::util::epoch_s() + 2.0 * TMP_AGE,
            ..scope(&root)
        };
        let run = root.file_name().unwrap().to_str().unwrap().to_string();
        let entry = |name: &str| shared.join(format!("acme-{run}-{name}"));
        let (outside, victim) = (root.join("outside"), root.join("outside/kept"));
        file(&victim, 4096);

        // A folder of the bot's with a sticky folder, a link out and a closed folder in it.
        let fill = |tree: &Path| {
            for rel in ["plain/a", "sticky/deep/b", "closed/c"] {
                file(&tree.join(rel), 4096);
            }
            symlink(&outside, tree.join("sticky/link")).unwrap();
            for (rel, mode) in [("sticky", 0o1777), ("closed", 0o000)] {
                let mode = std::fs::Permissions::from_mode(mode);
                std::fs::set_permissions(tree.join(rel), mode).unwrap();
            }
            give(tree, 10003);
        };
        let cache = root.join("home/.cache/pip");
        let data = root.join("ws/bot-moved.data");
        let (folder, loose) = (entry("folder"), entry("file"));
        for tree in [&cache, &data, &folder] {
            fill(tree);
        }
        file(&loose, 4096);
        give(&loose, 10003);
        let denied = std::fs::remove_file(&loose).unwrap_err();
        assert_eq!(denied.raw_os_error(), Some(libc::EPERM));
        println!("removing the bot's file from /tmp without taking it first: {denied}");
        for (class, path) in [
            (Class::HomeCache, &cache),
            (Class::OrphanedBotData, &data),
            (Class::Tmp, &folder),
            (Class::Tmp, &loose),
        ] {
            let freed = try_remove(&forged(class, path), &s, &[], || true);
            assert!(freed.is_ok_and(|b| b >= 4096), "{path:?} {freed:?}");
            assert!(path.symlink_metadata().is_err(), "{path:?}");
            println!("removed {} {}", class.name(), path.display());
        }
        assert_eq!((owner(&victim), owner(&outside)), (10002, 10002));

        // Root's, another user's and a lent turn user's files keep the whole entry, on top or deep inside.
        for uid in [0, 10004, 10100, 10163] {
            for deep in [false, true] {
                let tree = entry(&format!("foreign-{uid}-{deep}"));
                fill(&tree);
                let theirs = tree.join(if deep { "plain/a" } else { "" });
                chown(&theirs, Some(uid), None).unwrap();
                let kept = try_remove(&forged(Class::Tmp, &tree), &s, &[], || true);
                assert_eq!(kept, Err("foreign_owner"), "{uid}");
                assert!(tree.join("sticky/deep/b").exists() && owner(&theirs) == uid);
                println!("kept an entry holding a file or folder of user {uid}");
                chown(&theirs, Some(10003), None).unwrap();
                assert!(remove(&forged(Class::Tmp, &tree), &s) > 0);
            }
        }

        // A file with a second name is not taken from whoever uses it there.
        let (linked, second) = (entry("linked"), root.join("ws/second"));
        file(&linked, 4096);
        std::fs::hard_link(&linked, &second).unwrap();
        give(&linked, 10003);
        let kept = try_remove(&forged(Class::Tmp, &linked), &s, &[], || true);
        assert_eq!(kept, Err("hard_linked"));
        assert!(linked.exists() && owner(&second) == 10003);
        std::fs::remove_file(&second).unwrap();
        assert!(remove(&forged(Class::Tmp, &linked), &s) > 0);

        let link = entry("link");
        symlink(&outside, &link).unwrap();
        give(&link, 10003);
        let kept = try_remove(&forged(Class::Tmp, &link), &s, &[], || true);
        assert_eq!(kept, Err("changed"));
        assert!(victim.exists() && owner(&link) == 10003);
        println!("kept a hard-linked file, a symlink and what it leads to");
        lchown(&link, Some(10002), None).unwrap();
        std::fs::remove_file(&link).unwrap();
    }

    /// Run by hand as the test above, but with the Docker supervisor's CAP_SETUID and CAP_SETGID too
    /// (TICO_BOT_USER_PROOF).
    #[cfg(target_os = "linux")]
    #[test]
    fn what_the_bot_users_and_turn_users_processes_hold_open_stays() {
        use std::io::{BufRead, BufReader};
        use std::process::Stdio;
        if std::env::var_os("TICO_BOT_USER_PROOF").is_none() {
            return;
        }
        let (bot, gid) = crate::isolation::identity().unwrap();
        let (_g, root) = temp("bot-holds");
        let s = scope(&root);
        let holders = [bot, 10100].map(|uid| {
            let entry = root.join("tmp").join(format!("open-{uid}"));
            let open = entry.join("cache");
            file(&open, 4096);
            age_tree(&entry, 2.0 * TMP_AGE);
            let mut process = crate::isolation::std_command_as(Some((uid, gid)), "/bin/sh")
                .args(["-c", r#"exec 9<"$1"; echo open; exec cat"#, "sh"])
                .arg(&open)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .spawn()
                .unwrap();
            let mut line = String::new();
            let mut out = BufReader::new(process.stdout.take().unwrap());
            out.read_line(&mut line).unwrap();
            assert_eq!(line.trim(), "open");

            let mut plain = HashSet::new();
            let proc = PathBuf::from(format!("/proc/{}", process.id()));
            held_by(&proc, &mut plain);
            assert!(!plain.contains(&open), "the supervisor's own view");
            (uid, entry, open, process)
        });

        // The switches stay in their own threads, and callers at the same time leave this process's /proc entries
        // open to it.
        std::thread::scope(|threads| {
            for _ in 0..8 {
                threads.spawn(|| {
                    for _ in 0..25 {
                        let held = held_paths().unwrap();
                        assert!(holders.iter().all(|(_, _, open, _)| held.contains(open)));
                    }
                });
            }
        });
        assert_eq!(unsafe { libc::geteuid() }, 10002);
        assert_eq!(unsafe { libc::prctl(libc::PR_GET_DUMPABLE, 0, 0, 0, 0) }, 1);
        assert_eq!(std::fs::metadata("/proc/self").unwrap().uid(), 10002);
        println!("200 reads from 8 threads saw both users' files and left the process dumpable");

        for (uid, entry, _, mut process) in holders {
            let held = || Scope {
                held: Some(held_paths().unwrap()),
                ..s.clone()
            };
            let candidate = forged(Class::Tmp, &entry);
            let kept = try_remove(&candidate, &held(), &[], || true);
            assert_eq!(kept, Err("in_use"));
            println!("kept what a process of user {uid} holds open");
            drop(process.stdin.take());
            process.wait().unwrap();
            assert!(remove(&candidate, &held()) > 0);
        }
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
        let now = Live {
            held: Arc::new(move || {
                let paths = held_paths().expect("process paths are available on Linux");
                assert!(paths.contains(&source));
                Some(paths)
            }),
            ..live(&[], &[])
        };
        let tally = clean_sweep(&s, &|| false, &now);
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
        assert!(full.blocker().is_none() && !full.git);
        let capped = walk_capped(&tree, dev, None, 5);
        assert_eq!(capped.blocker(), Some("too_many_entries"));
        let unread = Tree {
            unread: true,
            ..Default::default()
        };
        assert_eq!(unread.blocker(), Some("unreadable"));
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
            &["builder", "prune", "-af", "--filter", "until=1h"]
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
        let socket = Path::new("/nonexistent/docker.sock");
        // Missing binary never fails or panics.
        assert_eq!(
            run_docker_prune(
                "tico-no-such-docker-binary-xyz",
                DOCKER_PRUNE,
                &env,
                socket,
                Duration::from_secs(5),
            )
            .await,
            None
        );
        // Non-zero exit (e.g. daemon not running or permission denied) returns None.
        assert_eq!(
            run_docker_prune(
                "/bin/sh",
                &["-c", "exit 1"],
                &env,
                socket,
                Duration::from_secs(5),
            )
            .await,
            None
        );
        // Hanging process is killed when the timeout expires.
        let started = Instant::now();
        assert_eq!(
            run_docker_prune(
                "/bin/sh",
                &["-c", "sleep 10"],
                &env,
                socket,
                Duration::from_millis(100),
            )
            .await,
            None
        );
        assert!(started.elapsed() < Duration::from_secs(5));
        // Successful fake docker script receives DOCKER_PRUNE args and reports reclaimed space.
        let (_g, root) = temp("fake-docker");
        let script = root.join("fake-docker.sh");
        crate::util::write_script(
            &script,
            "#!/bin/sh\necho \"args:$*\"\necho \"Total: 3.6GB\"\n",
        );
        let out = run_docker_prune(
            script.to_str().unwrap(),
            DOCKER_PRUNE,
            &env,
            socket,
            Duration::from_secs(5),
        )
        .await
        .unwrap();
        assert!(out.contains("args:builder prune -af --filter until=1h"));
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

    fn wheel_line(name: &str, contents: &[u8]) -> String {
        format!(
            "{name},sha256={},{}\n",
            URL_SAFE_NO_PAD.encode(Sha256::digest(contents)),
            contents.len()
        )
    }

    fn write(path: &Path, contents: &str) {
        file(path, 0);
        std::fs::write(path, contents).unwrap();
    }

    #[test]
    fn cache_reclaims_checksum_verified_package_files_and_protects_signins() {
        let (_g, root) = temp("checksums");
        let s = deny_scope(&root);
        let home = root.join("home");
        let uv = home.join(".cache/uv");
        let wheel = uv.join("archive-v0/abc123");
        let src = home.join(".cargo/registry/src");
        let krate = src.join("index.crates.io-1/acme-auth-1.0.0");
        let (python, sample, rust) = ("class Credentials: ...\n", "{}\n", "pub struct C;\n");
        let fill = || {
            write(&wheel.join("acme/credentials.py"), python);
            write(&wheel.join("acme/data/auth.json"), sample);
            write(
                &wheel.join("acme-1.0.dist-info/RECORD"),
                &(wheel_line("acme/credentials.py", python.as_bytes())
                    + &wheel_line("acme/data/auth.json", sample.as_bytes())
                    + "acme/hosts.yml,,\n"),
            );
            write(&krate.join("src/credentials.rs"), rust);
            write(
                &krate.join(".cargo-checksum.json"),
                &json!({"files": {"src/credentials.rs": hex::encode(Sha256::digest(rust))}})
                    .to_string(),
            );
        };
        fill();
        let got = plan(&s);
        for want in [&uv, &src] {
            let c = got.iter().find(|c| c.path == *want);
            assert!(c.is_some(), "{} not planned", want.display());
            assert!(remove(c.unwrap(), &s) > 0 && !want.exists());
        }
        // Everything the checksums do not account for keeps the whole cache: a changed file, one listed without a
        // checksum, one not listed, one beside a package without a list, and a browser profile or key however listed.
        for (cache, rel, contents) in [
            (&uv, "archive-v0/abc123/acme/data/auth.json", "{\"key\": 1}"),
            (&uv, "archive-v0/abc123/acme/hosts.yml", "acme.example"),
            (&uv, "archive-v0/abc123/acme/credentials.json", "{}"),
            (&uv, "archive-v0/def456/plain/credentials.py", python),
            (&uv, "archive-v0/abc123/profile/Login Data", "x"),
            (&uv, "archive-v0/abc123/id_ed25519", "x"),
            (&uv, "archive-v0/abc123/.credentials.json", "x"),
            (
                &src,
                "index.crates.io-1/acme-auth-1.0.0/src/credentials.rs",
                "changed",
            ),
            (
                &src,
                "index.crates.io-1/other-1.0.0/src/credentials.rs",
                rust,
            ),
        ] {
            fill();
            let path = cache.join(rel);
            let listed = std::fs::read_to_string(wheel.join("acme-1.0.dist-info/RECORD")).unwrap();
            write(&path, contents);
            if ["Login Data", "id_ed25519", ".credentials.json"]
                .iter()
                .any(|n| rel.ends_with(n))
            {
                let name = path.strip_prefix(&wheel).unwrap().to_str().unwrap();
                let listed = listed + &wheel_line(name, contents.as_bytes());
                write(&wheel.join("acme-1.0.dist-info/RECORD"), &listed);
            }
            let (planned, blocked) = survey(&s);
            assert!(planned.iter().all(|c| c.path != *cache), "{rel}");
            let left = blocked[&(Class::HomeCache, "credential_name")];
            assert!(left.0 >= 1 && left.1 > 0, "{rel}: {left:?}");
            assert_eq!(remove(&forged(Class::HomeCache, cache), &s), 0, "{rel}");
            assert_eq!(std::fs::read_to_string(&path).unwrap(), contents);
            std::fs::remove_file(&path).unwrap();
        }
        // A link listed as a package's file is still a link into a denied folder.
        fill();
        write(&home.join(".codex/auth.json"), sample);
        std::fs::remove_file(wheel.join("acme/data/auth.json")).unwrap();
        std::os::unix::fs::symlink(
            home.join(".codex/auth.json"),
            wheel.join("acme/data/auth.json"),
        )
        .unwrap();
        assert_eq!(remove(&forged(Class::HomeCache, &uv), &s), 0);
        assert!(home.join(".codex/auth.json").exists());
    }

    /// A clone of `origin.git` (`pushed_checkout`) at `tree` with everything pushed.
    fn clone_of_origin(root: &Path, tree: &Path) {
        std::fs::create_dir_all(tree.parent().unwrap()).unwrap();
        let (origin, to) = (root.join("origin.git"), tree.display().to_string());
        git(root, &["clone", "-q", origin.to_str().unwrap(), &to]);
    }

    fn live(held: &[&Path], assigned: &[&str]) -> Live {
        let held: HashSet<PathBuf> = held.iter().map(|p| p.to_path_buf()).collect();
        let assigned: HashSet<String> = assigned.iter().map(|b| b.to_string()).collect();
        Live {
            held: Arc::new(move || Some(held.clone())),
            assigned: Arc::new(move || Some(assigned.clone())),
        }
    }

    #[tokio::test]
    async fn orphan_data_reclaims_clean_nested_git_and_keeps_dirty_stashed_or_ignored() {
        let (_g, root) = temp("nested-git");
        let s = scope(&root);
        let ws = s.workspace.clone();
        pushed_checkout(&root, &root.join("seed"));
        // Source by a credential's name that origin has, and a build folder.
        write(&root.join("seed/src/credentials.py"), "class C: ...\n");
        write(&root.join("seed/src/token.ts"), "export {}\n");
        git(&root.join("seed"), &["add", "-A"]);
        git(&root.join("seed"), &["commit", "-qm", "source"]);
        git(&root.join("seed"), &["push", "-q", "origin", "main"]);
        let at = |bot: &str| ws.join(format!("bot-{bot}.data/q1/repo"));
        let bots = [
            "clean", "dirty", "stashed", "unpushed", "branch", "ignored", "hidden", "locked",
            "gone", "held", "back", "recent", "secret",
        ];
        for bot in bots {
            clone_of_origin(&root, &at(bot));
            write(&at(bot).join("node_modules/x/index.js"), "1\n");
        }
        write(&at("dirty").join("draft.md"), "unsaved");
        write(&at("stashed").join(".gitignore"), "changed\n");
        git(&at("stashed"), &["stash", "-q"]);
        git(
            &at("unpushed"),
            &["commit", "-q", "--allow-empty", "-m", "w"],
        );
        // The work is on a branch that is not checked out.
        git(&at("branch"), &["checkout", "-q", "-b", "side"]);
        git(&at("branch"), &["commit", "-q", "--allow-empty", "-m", "w"]);
        git(&at("branch"), &["checkout", "-q", "main"]);
        write(&at("ignored").join(".git/info/exclude"), "notes/\n");
        write(&at("ignored").join("notes/plan.md"), "kept out of Git");
        git(
            &at("hidden"),
            &["update-index", "--assume-unchanged", ".gitignore"],
        );
        write(&at("hidden").join(".gitignore"), "node_modules/\nmine\n");
        write(&at("locked").join(".git/index.lock"), "");
        // Its only origin is a repository in the folder that would go with it.
        let inner = ws.join("bot-gone.data/origin.git");
        git(
            &root,
            &[
                "clone",
                "-q",
                "--bare",
                "origin.git",
                inner.to_str().unwrap(),
            ],
        );
        git(
            &at("gone"),
            &["remote", "set-url", "origin", inner.to_str().unwrap()],
        );
        write(&ws.join("bot-secret.data/auth.json"), "{}");
        // One folder with a published checkout beside an unsaved one: only the first goes.
        let mixed = ws.join("bot-mixed.data");
        clone_of_origin(&root, &mixed.join("done"));
        clone_of_origin(&root, &mixed.join("busy"));
        write(&mixed.join("busy/draft.md"), "unsaved");
        for entry in std::fs::read_dir(&ws).unwrap().flatten() {
            age_tree(&entry.path(), ORPHAN_DATA_AGE + 600.0);
        }
        age(&at("recent").join("src/token.ts"), 60.0);

        let open = at("held").join("server.log");
        let live = live(&[&open], &["bot-back"]);
        let mut tally = Tally::default();
        orphan_checkouts(&s, &live, &env(), None, &|| false, &mut tally).await;
        // The plain folders are judged next, as in a clean-up: each one that stays is counted once.
        tally.left(survey(&live.scope(&s).unwrap()).1);
        assert!(!ws.join("bot-clean.data").exists());
        assert!(!mixed.join("done").exists() && mixed.join("busy/draft.md").exists());
        // A secret beside the checkout keeps the folder, not the checkout origin has.
        assert!(!at("secret").exists() && ws.join("bot-secret.data/auth.json").exists());
        for bot in bots {
            if !["clean", "secret"].contains(&bot) {
                assert!(at(bot).join("src/token.ts").exists(), "{bot}");
            }
        }
        assert!(at("dirty").join("draft.md").exists() && at("ignored").join("notes").exists());
        assert_eq!(tally.classes[&Class::OrphanedBotData].0, 3);
        let causes: BTreeMap<&str, u64> = tally
            .blocked
            .iter()
            .map(|((_, cause), (count, _))| (*cause, *count))
            .collect();
        assert_eq!(causes["unsaved_work"], 3); // dirty, hidden and mixed/busy
        assert_eq!(causes["unpushed"], 3); // unpushed, branch and gone
        assert_eq!(causes["stash"], 1);
        assert_eq!(causes["ignored_files"], 1);
        assert_eq!(causes["locked"], 1);
        assert!(causes["recent"] == 1 && causes["credential_name"] == 1);
        assert_eq!(causes["bare_repository"], 1); // gone's own origin
        let r = report(&tally, 1, 2, 30, 0.0);
        assert_eq!(r["blocked"].as_array().unwrap().len(), MOST_BLOCKED);
        assert!(r["blocked"][0]["bytes"].as_u64().unwrap() > 0);
        assert!(r["classes"][0]["reclaimed_bytes"].is_u64());
        let old = without_details(r);
        assert!(old.get("blocked").is_none() && old["classes"][0].get("reclaimed_bytes").is_none());
        // Nothing goes while the process list or the assignments are unknown.
        clone_of_origin(&root, &at("clean"));
        age_tree(&ws.join("bot-clean.data"), ORPHAN_DATA_AGE + 600.0);
        for blind in [
            Live {
                held: Arc::new(|| None),
                ..live.clone()
            },
            Live {
                assigned: Arc::new(|| None),
                ..live.clone()
            },
        ] {
            let mut t = Tally::default();
            orphan_checkouts(&s, &blind, &env(), None, &|| false, &mut t).await;
            assert!(t.classes.is_empty() && at("clean").exists());
        }
    }

    #[tokio::test]
    async fn a_checkout_that_stays_keeps_the_published_one_inside_it() {
        let (_g, root) = temp("nested-in-kept");
        let s = scope(&root);
        pushed_checkout(&root, &root.join("seed"));
        let app = s.workspace.join("bot-qa.data/app");
        let sub = app.join("libs/sub");
        let beside = s.workspace.join("bot-qa.data/done");
        for tree in [&app, &sub, &beside] {
            clone_of_origin(&root, tree);
        }
        write(&app.join("draft.md"), "unsaved");
        age_tree(&s.workspace.join("bot-qa.data"), ORPHAN_DATA_AGE + 600.0);
        assert!(published(&sub, &s.workspace, &env()).await.is_ok());
        let mut tally = Tally::default();
        orphan_checkouts(&s, &live(&[], &[]), &env(), None, &|| false, &mut tally).await;
        assert!(sub.join(".gitignore").exists() && sub.join(".git/HEAD").exists());
        assert!(app.join("draft.md").exists() && !beside.exists());
        let kept: Vec<_> = tally.blocked.iter().map(|(k, v)| (*k, v.0)).collect();
        assert_eq!(kept, [((Class::OrphanedBotData, "unsaved_work"), 1)]);
    }

    #[tokio::test]
    async fn a_bare_repository_in_a_departed_bots_folder_outlives_the_checkouts_beside_it() {
        let (_g, root) = temp("bare");
        let s = scope(&root);
        pushed_checkout(&root, &root.join("seed"));
        let data = s.workspace.join("bot-qa.data");
        clone_of_origin(&root, &data.join("done"));
        let bare = data.join("only-copy.git");
        git(&root, &["init", "-q", "--bare", bare.to_str().unwrap()]);
        // The second pass meets a folder with no checkout left in it.
        for _ in 0..2 {
            age_tree(&data, ORPHAN_DATA_AGE + 600.0);
            let mut tally = Tally::default();
            let live = live(&[], &[]);
            orphan_checkouts(&s, &live, &env(), None, &|| false, &mut tally).await;
            let now = live.scope(&s).unwrap();
            assert!(plan(&now).iter().all(|c| c.path != data));
            assert_eq!(remove(&forged(Class::OrphanedBotData, &data), &now), 0);
            assert!(bare.join("HEAD").exists() && !data.join("done").exists());
            assert_eq!(
                tally.blocked[&(Class::OrphanedBotData, "bare_repository")].0,
                1
            );
        }
    }

    #[test]
    fn the_report_names_each_volume_once_and_never_more_than_the_server_takes() {
        let at = |name: &'static str, dev: u64| (name, PathBuf::from(format!("/{dev}")), dev, dev);
        let names = |found: Vec<(&'static str, PathBuf, u64, u64)>| -> Vec<(&'static str, u64)> {
            let kept = distinct_volumes(found.into_iter());
            kept.into_iter()
                .map(|(name, _, free)| (name, free))
                .collect()
        };
        // Five volumes, two of them temp folders.
        assert_eq!(
            names(vec![
                at("workspace", 1),
                at("home", 2),
                at("tmp", 3),
                at("tmp", 4),
                at("docker", 5)
            ]),
            [("workspace", 1), ("home", 2), ("tmp", 3), ("docker", 5)]
        );
        // The first temp folder is on the workspace's volume: the second is the one named.
        assert_eq!(
            names(vec![
                at("workspace", 1),
                at("home", 1),
                at("tmp", 1),
                at("tmp", 4),
                at("docker", 4)
            ]),
            [("workspace", 1), ("tmp", 4)]
        );
        let (_g, root) = temp("volumes");
        let s = Scope {
            temps: vec![root.join("tmp"), PathBuf::from("/tmp"), "/dev".into()],
            ..scope(&root)
        };
        let named: Vec<_> = volumes(&s).into_iter().map(|v| v.0).collect();
        assert!(named.len() <= 4 && named.iter().collect::<HashSet<_>>().len() == named.len());
    }

    #[tokio::test]
    async fn a_departed_bot_that_returns_or_starts_a_git_step_during_the_check_keeps_its_checkout()
    {
        let (_g, root) = temp("nested-race");
        let s = Scope {
            assigned_dirs: Some(HashSet::new()),
            ..scope(&root)
        };
        let s = Arc::new(s);
        let data = s.workspace.join("bot-qa.data");
        let repo = data.join("repo");
        pushed_checkout(&root, &repo);
        age_tree(&data, ORPHAN_DATA_AGE + 600.0);
        let clear = Arc::new(vec![published(&repo, &s.workspace, &env()).await.unwrap()]);
        let c = forged(Class::OrphanedBotData, &data);
        let go = |live: Live| {
            let (c, data, clear, s) = (c.clone(), data.clone(), clear.clone(), s.clone());
            async move { remove_published(&c, &data, &clear, &s, &live).await }
        };
        assert_eq!(go(live(&[], &["bot-qa"])).await, Err("in_use"));
        let open = repo.join("app.log");
        assert_eq!(go(live(&[&open], &[])).await, Err("in_use"));
        let lock = repo.join(".git/index.lock");
        write(&lock, "");
        age_tree(&data, ORPHAN_DATA_AGE + 600.0);
        assert_eq!(go(live(&[], &[])).await, Err("in_use"));
        assert!(repo.join(".gitignore").exists());
        std::fs::remove_file(lock).unwrap();
        age_tree(&data, ORPHAN_DATA_AGE + 600.0);
        assert!(go(live(&[], &[])).await.is_ok_and(|freed| freed > 0));
        assert!(!data.exists());
    }

    #[tokio::test]
    async fn departed_generated_folders_go_oldest_first_in_bounded_passes() {
        let (_g, root) = temp("migrated-batch");
        let s = scope(&root);
        let old = |i: usize| ORPHAN_DATA_AGE + 600.0 + i as f64 * 60.0;
        let project = |i: usize| s.workspace.join(format!("bot-qa{i}.data/app"));
        let most = MIGRATED_AT_ONCE + 2;
        pushed_checkout(&root, &root.join("seed"));
        write(&root.join("seed/package.json"), "{}");
        write(&root.join("seed/package-lock.json"), "{}");
        git(&root.join("seed"), &["add", "-A"]);
        git(&root.join("seed"), &["commit", "-qm", "app"]);
        git(&root.join("seed"), &["push", "-q", "origin", "main"]);
        for i in 0..most {
            clone_of_origin(&root, &project(i));
            file(&project(i).join("node_modules/.package-lock.json"), 4096);
            age_tree(&project(i).join("node_modules"), old(i));
        }
        let live = live(&[], &[]);
        let mut tally = Tally::default();
        assert!(clear_migrated(&s, &live, &|| false, &mut tally).await);
        assert_eq!(
            tally.classes[&Class::MigratedCache].0,
            MIGRATED_AT_ONCE as u64
        );
        for i in 0..most {
            assert_eq!(project(i).join("node_modules").exists(), i < 2, "{i}");
        }
        assert!(!clear_migrated(&s, &live, &|| true, &mut tally).await);
        assert!(project(0).join("node_modules").exists());
        assert!(!clear_migrated(&s, &live, &|| false, &mut tally).await);
        assert!(!project(0).join("node_modules").exists() && project(0).join(".git").exists());
    }

    /// A departed bot's checkout with every kind of generated folder, some of them four folders below its data.
    fn departed_checkout(tree: &Path) -> Vec<PathBuf> {
        std::fs::create_dir_all(tree).unwrap();
        git(tree, &["init", "-q", "-b", "main"]);
        let ignored = "node_modules\ntarget/\n.venv/\nvenv/\n.next/\n.pytest_cache/\n.env*\n";
        write(&tree.join(".gitignore"), ignored);
        write(&tree.join("package.json"), "{}");
        write(&tree.join("pnpm-lock.yaml"), "");
        write(&tree.join("web/package.json"), "{}");
        git(tree, &["add", "-A"]);
        git(tree, &["commit", "-qm", "app"]);
        file(&tree.join("node_modules/left-pad/index.js"), 4096);
        file(&tree.join("web/node_modules/left-pad/index.js"), 4096);
        file(&tree.join("web/.next/BUILD_ID"), 16);
        file(&tree.join("web/.next/build-manifest.json"), 4096);
        cargo_target(&tree.join("target"));
        cargo_target(&tree.join(".pytest_cache"));
        for name in [".venv", "venv"] {
            file(&tree.join(name).join("pyvenv.cfg"), 64);
            file(&tree.join(name).join("lib/big"), 4096);
        }
        [
            "node_modules",
            "web/node_modules",
            "web/.next",
            "target",
            ".pytest_cache",
            ".venv",
            "venv",
        ]
        .iter()
        .map(|rel| tree.join(rel))
        .collect()
    }

    #[tokio::test]
    async fn a_departed_checkout_that_must_stay_still_loses_its_generated_folders() {
        let (_g, root) = temp("migrated-kept");
        let s = scope(&root);
        let tree = s.workspace.join("bot-qa.data/team/apps/acme");
        let caches = departed_checkout(&tree);
        // Everything that keeps the checkout itself: never pushed, edited, noted, a local .env, an abandoned lock.
        write(&tree.join("package.json"), "{\"edited\": true}");
        write(&tree.join("notes.md"), "mine");
        write(&tree.join(".env"), "A=1");
        write(&tree.join(".git/index.lock"), "");
        for cache in &caches {
            age_tree(cache, ORPHAN_DATA_AGE + 600.0);
        }
        let mut tally = Tally::default();
        assert!(!clear_migrated(&s, &live(&[], &["bot-qa"]), &|| false, &mut tally).await);
        assert!(caches.iter().all(|c| c.exists()), "its bot is still here");
        assert!(!clear_migrated(&s, &live(&[], &[]), &|| false, &mut tally).await);
        assert_eq!(tally.classes[&Class::MigratedCache].0, caches.len() as u64);
        for cache in &caches {
            assert!(!cache.exists(), "{cache:?}");
        }
        let read = |rel: &str| std::fs::read_to_string(tree.join(rel)).unwrap();
        assert_eq!(read("package.json"), "{\"edited\": true}");
        assert_eq!(
            (read("notes.md"), read(".env")),
            ("mine".into(), "A=1".into())
        );
        assert_eq!(read(".git/index.lock"), "");
        for rel in [
            ".git/HEAD",
            ".gitignore",
            "pnpm-lock.yaml",
            "web/package.json",
        ] {
            assert!(tree.join(rel).exists(), "{rel}");
        }
    }

    #[tokio::test]
    async fn a_departed_generated_folder_holding_anything_else_stays() {
        let (_g, root) = temp("migrated-stays");
        let s = scope(&root);
        let at = |case: &str| s.workspace.join(format!("bot-{case}.data/app"));
        for case in [
            "tracked",
            "staged",
            "untracked",
            "env",
            "auth",
            "nested",
            "linked",
            "untagged",
            "manifest",
            "shared",
            "recent",
        ] {
            let tree = at(case);
            departed_checkout(&tree);
            // One folder each, so that what stays is that case's own.
            for rel in [
                "web/node_modules",
                "web/.next",
                "target",
                ".pytest_cache",
                ".venv",
                "venv",
            ] {
                std::fs::remove_dir_all(tree.join(rel)).unwrap();
            }
        }
        let deps = |case: &str| at(case).join("node_modules");
        for case in ["tracked", "staged"] {
            let tree = at(case);
            git(&tree, &["add", "-f", "node_modules/left-pad/index.js"]);
            git(&tree, &["commit", "-qm", "vendored"]);
        }
        let index = "node_modules/left-pad/index.js";
        git(&at("staged"), &["rm", "-q", "--cached", index]);
        write(&at("untracked").join(".gitignore"), "target/\n");
        write(&deps("env").join(".env.local"), "A=1");
        write(&deps("auth").join("saved/auth.json"), "{}");
        git(&deps("nested"), &["init", "-q", "left-pad"]);
        let file_of = |case: &str| deps(case).join("left-pad/index.js");
        std::fs::hard_link(file_of("linked"), root.join("alias")).unwrap();
        file(&at("untagged").join("target/debug/big"), 4096);
        std::fs::remove_dir_all(deps("untagged")).unwrap();
        std::fs::remove_file(at("manifest").join("package.json")).unwrap();
        let other = s.workspace.join("bot-here.data");
        std::fs::create_dir_all(&other).unwrap();
        std::os::unix::fs::symlink(deps("shared"), other.join("node_modules")).unwrap();
        // A folder whose own `.git` is broken, in a checkout that ignores all of it.
        let outer = s.workspace.join("bot-broken.data/outer");
        std::fs::create_dir_all(&outer).unwrap();
        git(&outer, &["init", "-q", "-b", "main"]);
        write(&outer.join(".gitignore"), "*\n");
        std::fs::create_dir_all(outer.join("app/.git")).unwrap();
        write(&outer.join("app/package.json"), "{}");
        file(&outer.join("app/node_modules/left-pad/index.js"), 4096);
        for entry in std::fs::read_dir(&s.workspace).unwrap().flatten() {
            if entry.file_name() != "bot-recent.data" {
                age_tree(&entry.path(), ORPHAN_DATA_AGE + 600.0);
            }
        }
        let mut tally = Tally::default();
        assert!(!clear_migrated(&s, &live(&[], &[]), &|| false, &mut tally).await);
        assert!(tally.classes.is_empty(), "{:?}", tally.classes);
        for case in [
            "tracked",
            "staged",
            "untracked",
            "env",
            "auth",
            "nested",
            "linked",
            "manifest",
            "shared",
            "recent",
        ] {
            assert!(file_of(case).exists(), "{case}");
        }
        assert!(at("untagged").join("target/debug/big").exists());
        assert!(outer.join("app/node_modules/left-pad/index.js").exists());
        let blocked = |cause| tally.blocked[&(Class::MigratedCache, cause)].0;
        assert_eq!(blocked("unsaved_work"), 4); // tracked, staged, untracked, broken
        assert_eq!(blocked("credential_name"), 1);
        assert_eq!(blocked("git_checkout"), 1);
        assert_eq!(blocked("hard_linked"), 1);
        assert_eq!(blocked("recent"), 1);
    }

    #[tokio::test]
    async fn low_disk_docker_prunes_1h_only_on_dedicated_builder() {
        let (_g, root) = temp("builder");
        // A daemon with one old and one fresh cache record per owner, whose prune obeys the filter alone.
        let script = root.join("docker");
        crate::util::write_script(
            &script,
            &format!(
                "#!/bin/sh\necho \"$DOCKER_HOST $BUILDX_BUILDER ${{DOCKER_CONTEXT-none}} $*\" >> {0}/calls\n\
                 case \"$*\" in *until=1h*) rm -f {0}/cache/*-2h ;; esac\necho 'Total: 1GB'\n",
                root.display()
            ),
        );
        file(&root.join("cache/foreign-2h"), 4096);
        file(&root.join("cache/tico-10m"), 4096);
        file(&root.join("docker.sock"), 0);
        let mut builder = Builder {
            program: script.display().to_string(),
            socket: root.join("docker.sock"),
            dedicated: false,
        };
        // A shared or person's own daemon is never asked, with a shorter or a longer age.
        let mut shared = Tally::default();
        docker_build_cache_prune(&builder, &root, &env(), &mut shared).await;
        assert!(!root.join("calls").exists() && root.join("cache/foreign-2h").exists());
        assert_eq!(
            shared.blocked[&(Class::DockerBuildCache, "shared_builder")],
            (1, 0)
        );
        // Tico's own machine: the hour-old cache goes and what a build used since stays.
        builder.dedicated = true;
        let mut own = Tally::default();
        docker_build_cache_prune(&builder, &root, &env(), &mut own).await;
        assert_eq!(
            std::fs::read_to_string(root.join("calls")).unwrap(),
            format!(
                "unix://{} default none builder prune -af --filter until=1h\n",
                builder.socket.display()
            )
        );
        assert!(!root.join("cache/foreign-2h").exists() && root.join("cache/tico-10m").exists());
        assert!(own.blocked.is_empty());
    }
}
