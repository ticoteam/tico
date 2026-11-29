//! Per-checkout groups on the Docker runner. Every bot's files are group-shared with its turn users (the pool's
//! group), so the group alone would let one leased turn into every bot's checkout. Each checkout and worktree root
//! instead gets a group of its own (owner `bot`, mode 0770, plus an ACL entry for the supervisor's user), and a leased turn user is given only the groups of the
//! paths its turn runs in (crate::isolation::prefix_for). Below a root nothing changes: the pool's group still lets
//! that turn write the bot's files once it is inside.
//!
//! Not covered (SECURITY.md): turns on harnesses without `isolated_user` run as `bot`, the owner of every checkout,
//! as do watchers, worktree setup commands and the runner's own git; shared base clones (`repos/<base>`) stay open to
//! the pool's group, since every computer task worktree of that base needs them.
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

use crate::isolation::{open_at, pinned_parent};

/// Group ids above the image's users and pool, below the 65534 `nogroup`.
const FIRST: u32 = 20000;
const LAST: u32 = 59999;
const FILE: &str = "turn-groups.json";

struct Groups {
    file: Option<PathBuf>,
    /// Checkout root path to its group. Kept across restarts so a root keeps its group and no two roots share one.
    by_path: BTreeMap<String, u32>,
    /// The map's file was there but could not be read or parsed at start, so a root interrupted mid-borrow cannot be
    /// told by its record (gate_one).
    lost: bool,
}

static GROUPS: OnceLock<Mutex<Groups>> = OnceLock::new();
/// A leased turn user's checkout groups, read whenever a command is started as that user.
static GRANTS: OnceLock<Mutex<HashMap<u32, BTreeSet<u32>>>> = OnceLock::new();

fn groups() -> &'static Mutex<Groups> {
    GROUPS.get_or_init(|| {
        Mutex::new(Groups {
            file: None,
            by_path: BTreeMap::new(),
            lost: false,
        })
    })
}

fn grants() -> &'static Mutex<HashMap<u32, BTreeSet<u32>>> {
    GRANTS.get_or_init(Default::default)
}

/// Load the group map from the supervisor's state directory (closed to bot code).
pub fn initialize(state_dir: &Path) {
    let file = state_dir.join(FILE);
    let (by_path, lost) = load(&file);
    if lost {
        crate::util::log(&format!(
            "Tico runner: cannot read {}; checkout roots left mid-change are finished without it",
            file.display()
        ));
    }
    let mut g = groups().lock().unwrap();
    g.file = Some(file);
    g.by_path = by_path;
    g.lost = lost;
}

/// The saved map, and whether it is lost: a file was there that could not be read or parsed (none yet is not lost),
/// now or at an earlier start whose scan has not yet finished cleanly. A lost map leaves a mark beside it, so saving
/// the next root's group cannot hide the loss from a later restart before every root is seen again (`found`).
fn load(file: &Path) -> (BTreeMap<String, u32>, bool) {
    let mark = lost_mark(file);
    let marked = mark.symlink_metadata().is_ok();
    let parsed = match std::fs::read_to_string(file) {
        Ok(text) => serde_json::from_str::<BTreeMap<String, u32>>(&text).ok(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Some(BTreeMap::new()),
        Err(_) => None,
    };
    let Some(map) = parsed else {
        if !marked {
            let _ = std::fs::write(&mark, "");
        }
        return (BTreeMap::new(), true);
    };
    let map = map
        .into_iter()
        .filter(|(_, g)| (FIRST..=LAST).contains(g))
        .collect();
    (map, marked)
}

fn lost_mark(file: &Path) -> PathBuf {
    file.with_extension("lost")
}

/// A whole scan gated every root it could without an error: whatever a lost map left mid-change is finished now.
fn found(g: &mut Groups) {
    if !g.lost {
        return;
    }
    if let Some(file) = &g.file {
        let mark = lost_mark(file);
        if std::fs::remove_file(&mark).is_err() && mark.symlink_metadata().is_ok() {
            return;
        }
    }
    g.lost = false;
}

/// Whether roots are gated here: only where turns can run as leased users.
fn wanted() -> bool {
    crate::isolation::enabled() && crate::turn_users::available()
}

/// The supplementary groups `uid` runs with (none for `bot` or any user without a grant).
pub fn granted(uid: u32) -> Vec<u32> {
    grants()
        .lock()
        .unwrap()
        .get(&uid)
        .map(|s| s.iter().copied().collect())
        .unwrap_or_default()
}

/// Let a leased turn user into these checkout roots, for its commands from now on.
pub fn grant(uid: u32, gids: &[u32]) {
    if gids.is_empty() {
        return;
    }
    grants()
        .lock()
        .unwrap()
        .entry(uid)
        .or_default()
        .extend(gids);
}

/// Before the UID can be lent to another turn.
pub fn revoke(uid: u32) {
    grants().lock().unwrap().remove(&uid);
}

/// Gate each path that is a bot-owned checkout or worktree root and return the groups now on those roots.
/// A path that is not one (a missing directory, the workspace itself, a supervisor-owned folder) is left alone.
pub async fn gate(paths: Vec<PathBuf>) -> Vec<u32> {
    if !wanted() {
        return vec![];
    }
    tokio::task::spawn_blocking(move || gate_blocking(&paths))
        .await
        .unwrap_or_default()
}

pub fn gate_blocking(paths: &[PathBuf]) -> Vec<u32> {
    gate_all(paths).0
}

/// The groups now on these roots, and whether every root was gated or left alone without an error.
fn gate_all(paths: &[PathBuf]) -> (Vec<u32>, bool) {
    let Some((bot, _)) = crate::isolation::identity() else {
        return (vec![], false);
    };
    let mut clean = true;
    let mut out = BTreeSet::new();
    for path in paths.iter().collect::<BTreeSet<_>>() {
        match gate_one(path, bot, false) {
            Ok(Some(gid)) => {
                out.insert(gid);
            }
            Ok(None) => {}
            Err(e) => {
                clean = false;
                crate::util::log(&format!(
                    "Tico runner: cannot give {} its own group: {e}",
                    path.display()
                ))
            }
        }
    }
    (out.into_iter().collect(), clean)
}

/// The workspace's checkouts (`<ws>/<name>`), task-lane worktrees (`<ws>/sessions/<bot>/<task>`) and computer
/// task worktrees (`<ws>/tasks/<task>/<repository>`), so a checkout no turn has run in yet is closed to leased turns too.
pub fn gate_workspace(workspace: &Path) {
    if !wanted() {
        return;
    }
    // A folder that cannot be listed may hide an interrupted root, so the scan is then not clean (found).
    let mut listed = true;
    let mut children = |dir: &Path| -> Vec<PathBuf> {
        listing(
            std::fs::read_dir(dir).map(|r| r.map(|e| e.map(|e| e.path()))),
            &mut listed,
        )
    };
    let mut roots = children(workspace);
    for lane in children(&workspace.join("sessions")) {
        roots.extend(children(&lane));
    }
    // A computer task's worktrees sit one level inside its folder (`tasks/<task>/<repository>`).
    for task in children(&workspace.join("tasks")) {
        roots.extend(children(&task));
    }
    let Some((bot, _)) = crate::isolation::identity() else {
        return;
    };
    // The folders that hold other bots' checkouts are writable by the pool's group, so without the sticky bit a
    // leased turn could rename a sibling's checkout aside and put its own in its place.
    let mut holders = vec![
        workspace.to_path_buf(),
        workspace.join("sessions"),
        workspace.join("tasks"),
        workspace.join("repos"),
    ];
    holders.extend(children(&workspace.join("sessions")));
    for dir in holders {
        if let Err(e) = seal(&dir, bot) {
            crate::util::log(&format!(
                "Tico runner: cannot keep turns from renaming entries in {}: {e}",
                dir.display()
            ));
        }
    }
    if gate_all(&roots).1 && listed {
        found(&mut groups().lock().unwrap());
    }
}

/// The paths a folder listing gave. A folder that is not there or is a file holds no roots; any other error, on the
/// folder or on one of its entries, leaves `listed` false.
fn listing<I: IntoIterator<Item = std::io::Result<PathBuf>>>(
    read: std::io::Result<I>,
    listed: &mut bool,
) -> Vec<PathBuf> {
    use std::io::ErrorKind::{NotADirectory, NotFound};
    match read {
        Ok(entries) => entries
            .into_iter()
            .filter_map(|e| e.map_err(|_| *listed = false).ok())
            .collect(),
        Err(e) if matches!(e.kind(), NotFound | NotADirectory) => vec![],
        Err(_) => {
            *listed = false;
            vec![]
        }
    }
}

/// Set the sticky bit on a group-writable folder, so only an entry's owner (or the folder's) can rename or remove it.
fn seal(dir: &Path, bot: u32) -> std::io::Result<()> {
    let Some((parent, name)) = pinned_parent(dir) else {
        return Ok(());
    };
    let Some(fd) = open_at(
        parent.as_raw_fd(),
        &name,
        libc::O_RDONLY | libc::O_DIRECTORY,
    ) else {
        return Ok(());
    };
    let info = stat(fd.as_raw_fd())?;
    let mode = u32::from(info.st_mode) & 0o7777;
    if mode & 0o020 == 0 || mode & 0o1000 != 0 {
        return Ok(());
    }
    // SAFETY: geteuid has no preconditions.
    let me = unsafe { libc::geteuid() };
    if info.st_uid != me && info.st_uid != bot {
        return Ok(());
    }
    let fd = fd.as_raw_fd();
    // As in gate_one: a mode change on the bot's folder borrows ownership on the pinned descriptor.
    // SAFETY: fchown and fchmod on the pinned descriptor.
    if info.st_uid != me && unsafe { libc::fchown(fd, me, info.st_gid) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    let changed = if unsafe { libc::fchmod(fd, (mode | 0o1000) as libc::mode_t) } != 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    };
    // SAFETY: as above.
    if info.st_uid != me && unsafe { libc::fchown(fd, info.st_uid, info.st_gid) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    changed
}

/// Make the folder a new worktree or checkout is about to fill, already gated, so the bot's files are never open to
/// the pool's group (a leased turn could otherwise read them, or hard-link them away, while git writes them).
pub async fn prepare(path: PathBuf) {
    if !wanted() {
        return;
    }
    let Some((bot, _)) = crate::isolation::identity() else {
        return;
    };
    let shown = path.display().to_string();
    let made = tokio::task::spawn_blocking(move || {
        crate::isolation::mkdir(&path, 0o700)?;
        gate_one(&path, bot, true)
    })
    .await;
    match made {
        Ok(Ok(_)) => {}
        Ok(Err(e)) => crate::util::log(&format!(
            "Tico runner: cannot give {shown} its own group before filling it: {e}"
        )),
        Err(e) => crate::util::log(&format!(
            "Tico runner: cannot give {shown} its own group before filling it: {e}"
        )),
    }
}

/// `fresh` also takes an empty folder that has no `.git` yet (prepare).
fn gate_one(path: &Path, bot: u32, fresh: bool) -> std::io::Result<Option<u32>> {
    let Some((parent, name)) = pinned_parent(path) else {
        return Ok(None);
    };
    let Some(fd) = open_at(
        parent.as_raw_fd(),
        &name,
        libc::O_RDONLY | libc::O_DIRECTORY,
    ) else {
        return Ok(None);
    };
    // Held from before the root is read and through the ownership change, so two gatings of one root (a turn's and
    // the heartbeat's) never interleave, and none decides from what it read while another had the root borrowed.
    let mut g = groups().lock().unwrap();
    let info = stat(fd.as_raw_fd())?;
    // A checkout or worktree root holds `.git` (a directory, or a file naming the main checkout's).
    let dot_git = std::ffi::CString::new(".git").unwrap();
    let mut probe = std::mem::MaybeUninit::<libc::stat>::uninit();
    // SAFETY: fstatat on a descriptor this process owns, without following a link.
    let probed = unsafe {
        libc::fstatat(
            fd.as_raw_fd(),
            dot_git.as_ptr(),
            probe.as_mut_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } == 0;
    // A probe that failed other than for a missing `.git` cannot say whether this is a checkout.
    let maybe_checkout = !probed && probe_unknown(std::io::Error::last_os_error().raw_os_error());
    let checkout = probed
        || (fresh
            && std::fs::read_dir(format!("/proc/self/fd/{}", fd.as_raw_fd()))
                .is_ok_and(|mut d| d.next().is_none()));
    // SAFETY: geteuid has no preconditions.
    let me = unsafe { libc::geteuid() };
    // Spelled one way however the caller wrote it. Never resolved through a link: the open above refuses one, so a
    // bot that swaps its checkout for a link to another's cannot get that checkout's group for its turn.
    let key = path.components().collect::<PathBuf>().display().to_string();
    let existing_acl = acl_of(fd.as_raw_fd());
    let interrupted = interrupted(
        info.st_uid,
        info.st_gid,
        me,
        g.by_path.contains_key(&key),
        g.lost,
        &existing_acl,
    );
    if (checkout || maybe_checkout)
        && !interrupted
        && unresolved(info.st_uid, me, g.lost, &existing_acl)
    {
        return Err(std::io::Error::other(
            "held by the runner and its ACL cannot be read; kept as it is until it can",
        ));
    }
    if !(info.st_uid == bot || interrupted) || !checkout {
        return Ok(None);
    }
    let current = (FIRST..=LAST).contains(&info.st_gid).then_some(info.st_gid);
    let holder = |gid: u32| {
        g.by_path
            .iter()
            .find(|(_, v)| **v == gid)
            .map(|(k, _)| k.clone())
    };
    // The group already on the root stays (a running turn holds it) unless another root has it in the map.
    let gid = match current.filter(|c| holder(*c).is_none_or(|k| k == key)) {
        Some(c) => c,
        None => match g.by_path.get(&key) {
            Some(gid) => *gid,
            None => {
                let used: BTreeSet<u32> = g.by_path.values().copied().collect();
                (FIRST..=LAST)
                    .find(|c| !used.contains(c) && !system_group(*c))
                    .ok_or_else(|| std::io::Error::other("no free checkout group"))?
            }
        },
    };
    if g.by_path.get(&key) != Some(&gid) {
        g.by_path.insert(key, gid);
        save(&g)?;
    }
    let mode = u32::from(info.st_mode) & 0o7777;
    let wanted_mode = (mode & 0o7000) | 0o770;
    let acl = supervisor_acl(me);
    let fd = fd.as_raw_fd();
    if mode == wanted_mode && !interrupted && existing_acl == Acl::Set(acl.clone()) {
        // SAFETY: fchown on the pinned descriptor.
        if info.st_gid != gid && unsafe { libc::fchown(fd, bot, gid) } != 0 {
            return Err(std::io::Error::last_os_error());
        }
        return Ok(Some(gid));
    }
    // The pool's group may keep the root through the borrow only if it already had every permission there.
    let shared_full = !fresh && group_has_all(mode, &existing_acl);
    let mut root = Pinned(fd);
    hand_over(
        &mut root,
        me,
        bot,
        info.st_gid,
        gid,
        mode,
        &acl,
        shared_full,
    )
    .map(|()| Some(gid))
}

/// Whether a supervisor-owned root is one this runner was gating when it stopped, to be finished and handed back:
/// it has a checkout group (the borrow took it at once), or it kept its shared group (hand_over) and its own group was
/// recorded before the borrow. When that record is lost, a root carrying no ACL or the supervisor's own counts too:
/// one the supervisor owns for itself is never gated, so it never has the second, and no checkout root is the
/// supervisor's (the two-user layout gives them all to the bot).
fn interrupted(uid: u32, gid: u32, me: u32, recorded: bool, lost: bool, acl: &Acl) -> bool {
    let ours = match acl {
        Acl::Absent => true,
        Acl::Set(a) => *a == supervisor_acl(me),
        Acl::Unknown => false,
    };
    uid == me && ((FIRST..=LAST).contains(&gid) || recorded || (lost && ours))
}

/// Whether a failed `.git` probe leaves it unknown if the root is a checkout: anything but a missing entry.
fn probe_unknown(errno: Option<i32>) -> bool {
    errno != Some(libc::ENOENT)
}

/// A root the runner holds while the map is lost, whose ACL cannot be read: it may be one left mid-borrow, so the
/// scan that skips it is not clean and the lost-map mark stays (gate_workspace).
fn unresolved(uid: u32, me: u32, lost: bool, acl: &Acl) -> bool {
    uid == me && lost && *acl == Acl::Unknown
}

/// Whether the root's owning group may do everything there now. With an extended ACL the mode's group bits are the
/// mask, not the owning group's entry, so that entry is read; an ACL this cannot read or parse counts as no.
fn group_has_all(mode: u32, acl: &Acl) -> bool {
    if mode & 0o070 != 0o070 {
        return false;
    }
    let acl = match acl {
        Acl::Absent => return true,
        Acl::Set(a) => a.as_slice(),
        Acl::Unknown => return false,
    };
    let Some(entries) = acl.strip_prefix(&2u32.to_le_bytes()[..]) else {
        return false;
    };
    if entries.is_empty() || entries.len() % 8 != 0 {
        return false;
    }
    // A named user is matched before any group, so one with less than everything would gain through the group
    // once the supervisor's ACL replaces its entry.
    let tag = |e: &[u8]| u16::from_le_bytes([e[0], e[1]]);
    let full = |e: &[u8]| u16::from_le_bytes([e[2], e[3]]) & 7 == 7;
    entries.chunks(8).all(|e| tag(e) != 0x02 || full(e))
        && entries.chunks(8).find(|e| tag(e) == 0x04).is_some_and(full)
}

/// The changes gate_one makes to a root, on its pinned descriptor (a fake in the tests). `None` keeps that id.
trait Inode {
    fn chown(&mut self, uid: Option<u32>, gid: Option<u32>) -> std::io::Result<()>;
    fn set_acl(&mut self, acl: &[u8]) -> std::io::Result<()>;
    fn chmod(&mut self, mode: u32) -> std::io::Result<()>;
}

struct Pinned(i32);

impl Inode for Pinned {
    fn chown(&mut self, uid: Option<u32>, gid: Option<u32>) -> std::io::Result<()> {
        // SAFETY: fchown on the pinned descriptor; -1 (u32::MAX) leaves that id as it is.
        if unsafe { libc::fchown(self.0, uid.unwrap_or(u32::MAX), gid.unwrap_or(u32::MAX)) } != 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(())
    }

    fn set_acl(&mut self, acl: &[u8]) -> std::io::Result<()> {
        write_acl(self.0, acl)
    }

    fn chmod(&mut self, mode: u32) -> std::io::Result<()> {
        // SAFETY: fchmod on the pinned descriptor.
        if unsafe { libc::fchmod(self.0, mode as libc::mode_t) } != 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(())
    }
}

/// Set the root's ACL and mode and give it group `gid` (its `shared` group again when the ACL cannot be set).
/// The supervisor may change any owner (CAP_CHOWN) but only its own inode's mode and ACL (no CAP_FOWNER), so the
/// change borrows ownership and hands it back.
#[allow(clippy::too_many_arguments)]
fn hand_over(
    root: &mut impl Inode,
    me: u32,
    bot: u32,
    shared: u32,
    gid: u32,
    mode: u32,
    acl: &[u8],
    shared_full: bool,
) -> std::io::Result<()> {
    // The bot's own git may be in the root meanwhile: `tico task worktree add` runs as the bot in its own process,
    // outside this mutex, and the heartbeat gates the worktree it has just made (#4911). Where the root's group already
    // has every permission, the borrow keeps that group, so the bot still gets in through it and the group gains
    // nothing; the new group comes in a chown of its own once the bot owns the root again, since a lookup can see one
    // chown of both ids half done (the supervisor's owner with the new group) and refuse the bot. A fresh folder
    // (prepare) has nothing in it yet, and a narrower group must not widen: both take the new group at once
    // (`shared_full`, from gate_one).
    let keep = shared_full;
    let borrowed = if keep { shared } else { gid };
    root.chown(Some(me), (!keep).then_some(gid))?;
    let installed = root.set_acl(acl);
    // Without the ACL the root keeps the shared group, which the supervisor's own git needs (supervisor_acl). Once
    // the ACL is on, its group entry has everything, so the root takes the new group even if the mode then fails.
    let group = if installed.is_ok() { gid } else { shared };
    let changed = installed.and_then(|()| root.chmod((mode & 0o7000) | 0o770));
    root.chown(Some(bot), None)?;
    if group != borrowed {
        root.chown(None, Some(group))?;
    }
    changed
}

/// The root's ACL: its owner, the supervisor's user and its group get everything, others nothing. The supervisor
/// runs git in checkouts as itself (crate::gitrun), and git checks with access(2), which ignores the supervisor's
/// capabilities: it reaches the checkout through this entry, as it did through the shared group, and a turn user
/// (another UID with the same group) gains nothing from it.
fn supervisor_acl(supervisor: u32) -> Vec<u8> {
    const UNDEFINED: u32 = u32::MAX;
    let mut out = 2u32.to_le_bytes().to_vec();
    // Sorted by tag as the kernel requires: owner, named user, owning group, mask, other.
    for (tag, perm, id) in [
        (0x01u16, 7u16, UNDEFINED),
        (0x02, 7, supervisor),
        (0x04, 7, UNDEFINED),
        (0x10, 7, UNDEFINED),
        (0x20, 0, UNDEFINED),
    ] {
        out.extend(tag.to_le_bytes());
        out.extend(perm.to_le_bytes());
        out.extend(id.to_le_bytes());
    }
    out
}

#[cfg(target_os = "linux")]
const ACL_NAME: &std::ffi::CStr = c"system.posix_acl_access";

/// A root's access ACL as gate_one reads it. One that is there but could not be read is not taken for none.
#[derive(Debug, PartialEq)]
enum Acl {
    Absent,
    Set(Vec<u8>),
    Unknown,
}

#[cfg(target_os = "linux")]
fn acl_of(fd: i32) -> Acl {
    // SAFETY: a zero-length query writes nothing and returns the value's size.
    let size = unsafe { libc::fgetxattr(fd, ACL_NAME.as_ptr(), std::ptr::null_mut(), 0) };
    if size < 0 {
        return match std::io::Error::last_os_error().raw_os_error() {
            Some(libc::ENODATA) => Acl::Absent,
            _ => Acl::Unknown,
        };
    }
    let mut buf = vec![0u8; size as usize];
    // SAFETY: the buffer is as long as the length passed.
    let n = unsafe { libc::fgetxattr(fd, ACL_NAME.as_ptr(), buf.as_mut_ptr().cast(), buf.len()) };
    if n < 0 {
        // Gone now, or grown since the size was read: either way not a value to decide from.
        return Acl::Unknown;
    }
    buf.truncate(n as usize);
    Acl::Set(buf)
}

#[cfg(target_os = "linux")]
fn write_acl(fd: i32, acl: &[u8]) -> std::io::Result<()> {
    // SAFETY: the value is as long as the length passed.
    if unsafe { libc::fsetxattr(fd, ACL_NAME.as_ptr(), acl.as_ptr().cast(), acl.len(), 0) } != 0 {
        return Err(std::io::Error::other(format!(
            "no ACL on this filesystem, so the checkout stays shared: {}",
            std::io::Error::last_os_error()
        )));
    }
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn acl_of(_: i32) -> Acl {
    Acl::Unknown
}

#[cfg(not(target_os = "linux"))]
fn write_acl(_: i32, _: &[u8]) -> std::io::Result<()> {
    Err(std::io::Error::other("checkout groups need Linux"))
}

fn stat(fd: i32) -> std::io::Result<libc::stat> {
    let mut raw = std::mem::MaybeUninit::<libc::stat>::uninit();
    // SAFETY: fstat on a descriptor this process owns.
    if unsafe { libc::fstat(fd, raw.as_mut_ptr()) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(unsafe { raw.assume_init() })
}

/// A group the image already names (its members would get into the checkout).
fn system_group(gid: u32) -> bool {
    // SAFETY: getgrgid reads the group database; only the null check is used.
    !unsafe { libc::getgrgid(gid) }.is_null()
}

fn save(g: &Groups) -> std::io::Result<()> {
    let Some(file) = &g.file else { return Ok(()) };
    let temporary = file.with_extension("json.tmp");
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let mut out = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&temporary)?;
        out.write_all(
            serde_json::to_string(&g.by_path)
                .map_err(std::io::Error::other)?
                .as_bytes(),
        )?;
        out.sync_all()?;
    }
    std::fs::rename(&temporary, file)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SUPERVISOR: u32 = 10002;
    const POOL: u32 = 10002;
    const BOT: u32 = 10003;
    const TURN: u32 = 10150;
    const OWN: u32 = 20000;

    /// A root as the kernel checks it: owner, group and other bits, and with an ACL the supervisor's entry and the
    /// mask. After every change it notes what the bot and a leased turn user (in the pool's group) may do there.
    struct Fake {
        uid: u32,
        gid: u32,
        mode: u32,
        acl: bool,
        /// With an ACL, the owning group's own entry; the mode's group bits are then the mask.
        group_entry: u32,
        refuse_acl: bool,
        refuse_group: bool,
        refuse_mode: bool,
        seen: Vec<(u32, u32)>,
    }

    impl Fake {
        fn new(mode: u32) -> Fake {
            let mut f = Fake {
                uid: BOT,
                gid: POOL,
                mode,
                acl: false,
                group_entry: 0,
                refuse_acl: false,
                refuse_group: false,
                refuse_mode: false,
                seen: vec![],
            };
            f.note();
            f
        }

        fn may(&self, uid: u32, groups: &[u32]) -> u32 {
            let (owner, group, other) = ((self.mode >> 6) & 7, (self.mode >> 3) & 7, self.mode & 7);
            if uid == self.uid {
                owner
            } else if self.acl && uid == SUPERVISOR {
                // The supervisor's entry stops at the mask (the group bits).
                group
            } else if groups.contains(&self.gid) {
                if self.acl {
                    self.group_entry & group
                } else {
                    group
                }
            } else {
                other
            }
        }

        fn note(&mut self) {
            let seen = (self.may(BOT, &[POOL]), self.may(TURN, &[POOL]));
            self.seen.push(seen);
        }
    }

    impl Inode for Fake {
        fn chown(&mut self, uid: Option<u32>, gid: Option<u32>) -> std::io::Result<()> {
            if uid.is_none() && self.refuse_group {
                return Err(std::io::Error::other("group change refused"));
            }
            // One chown changing both ids is seen half done by a lookup that does not take the inode's lock.
            if let (Some(_), Some(g)) = (uid, gid) {
                let gid_first = self.gid;
                self.gid = g;
                self.note();
                self.gid = gid_first;
            }
            self.uid = uid.unwrap_or(self.uid);
            self.gid = gid.unwrap_or(self.gid);
            self.note();
            Ok(())
        }

        fn set_acl(&mut self, _: &[u8]) -> std::io::Result<()> {
            if self.refuse_acl {
                return Err(std::io::Error::other("no ACL"));
            }
            self.acl = true;
            self.group_entry = 7;
            self.mode = (self.mode & 0o7000) | 0o770;
            self.note();
            Ok(())
        }

        fn chmod(&mut self, mode: u32) -> std::io::Result<()> {
            if self.refuse_mode {
                return Err(std::io::Error::other("mode change refused"));
            }
            self.mode = mode;
            self.note();
            Ok(())
        }
    }

    /// The root's ACL as the kernel gives it back: owner, owning group, mask (the group bits), other.
    fn acl_on(root: &Fake) -> Acl {
        if !root.acl {
            return Acl::Absent;
        }
        Acl::Set({
            let mut out = 2u32.to_le_bytes().to_vec();
            for (tag, perm) in [
                (0x01u16, (root.mode >> 6) & 7),
                (0x04, root.group_entry),
                (0x10, (root.mode >> 3) & 7),
                (0x20, root.mode & 7),
            ] {
                out.extend(tag.to_le_bytes());
                out.extend((perm as u16).to_le_bytes());
                out.extend(u32::MAX.to_le_bytes());
            }
            out
        })
    }

    /// As gate_one decides it.
    fn gate(root: &mut Fake, fresh: bool) -> std::io::Result<()> {
        let mode = root.mode;
        let shared_full = !fresh && group_has_all(mode, &acl_on(root));
        hand_over(root, SUPERVISOR, BOT, root.gid, OWN, mode, &[], shared_full)
    }

    #[test]
    fn the_bot_keeps_its_way_into_a_group_shared_root_while_it_is_gated() {
        // The bot's `tico task worktree add` runs git in its new worktree while the heartbeat gates it (#4911).
        let mut root = Fake::new(0o775);
        gate(&mut root, false).unwrap();
        let refused: Vec<_> = root.seen.iter().filter(|(bot, _)| bot & 1 == 0).collect();
        assert!(refused.is_empty(), "the bot was shut out: {:?}", root.seen);
        assert_eq!(
            (root.uid, root.gid, root.mode, root.acl),
            (BOT, OWN, 0o770, true)
        );
        assert_eq!(
            root.may(TURN, &[POOL]),
            0,
            "the pool's group is shut out at the end"
        );
    }

    #[test]
    fn a_leased_turn_never_gains_while_a_root_is_gated() {
        for (mode, fresh) in [
            (0o775, false),
            (0o770, false),
            (0o755, false),
            (0o750, false),
            (0o700, true),
        ] {
            let mut root = Fake::new(mode);
            let before = root.may(TURN, &[POOL]);
            gate(&mut root, fresh).unwrap();
            for (_, turn) in &root.seen {
                assert_eq!(
                    turn & !before,
                    0,
                    "mode {mode:o}: the turn gained {turn:o}: {:?}",
                    root.seen
                );
            }
            assert_eq!(
                (root.uid, root.gid, root.mode),
                (BOT, OWN, 0o770),
                "mode {mode:o}"
            );
        }
    }

    #[test]
    fn a_root_without_acls_goes_back_to_the_bot_with_its_shared_group() {
        let mut root = Fake::new(0o775);
        root.refuse_acl = true;
        assert!(gate(&mut root, false).is_err());
        assert_eq!((root.uid, root.gid), (BOT, POOL));
    }

    #[test]
    fn a_root_whose_acl_shuts_out_its_group_stays_shut_to_the_pool() {
        // group::--- with mask::rwx shows as 0770: the mode alone would keep the pool's group through the borrow and
        // hand it the new ACL's rwx until the last chown, or for good when that chown fails.
        for refuse_group in [false, true] {
            let mut root = Fake::new(0o770);
            root.acl = true;
            root.refuse_group = refuse_group;
            root.seen.clear();
            root.note();
            let before = root.may(TURN, &[POOL]);
            assert_eq!(before, 0);
            let _ = gate(&mut root, false);
            for (_, turn) in &root.seen {
                assert_eq!(*turn, 0, "the turn got in: {:?}", root.seen);
            }
        }
    }

    #[test]
    fn a_failed_group_change_leaves_the_root_with_the_bot_and_no_wider_than_before() {
        let mut root = Fake::new(0o775);
        root.refuse_group = true;
        assert!(gate(&mut root, false).is_err());
        assert_eq!((root.uid, root.gid), (BOT, POOL));
        assert_eq!(root.may(TURN, &[POOL]) & !0o7, 0);
    }

    #[test]
    fn a_root_left_mid_borrow_is_finished_after_a_restart_even_without_the_map() {
        let ours = supervisor_acl(SUPERVISOR);
        // Recorded: finished whatever its ACL.
        assert!(interrupted(
            SUPERVISOR,
            POOL,
            SUPERVISOR,
            true,
            false,
            &Acl::Absent
        ));
        // An older runner's borrow carries the checkout group itself.
        assert!(interrupted(
            SUPERVISOR,
            OWN,
            SUPERVISOR,
            false,
            false,
            &Acl::Absent
        ));
        // The map could not be read: a root with no ACL yet, or with the supervisor's, is still finished.
        assert!(interrupted(
            SUPERVISOR,
            POOL,
            SUPERVISOR,
            false,
            true,
            &Acl::Absent
        ));
        assert!(interrupted(
            SUPERVISOR,
            POOL,
            SUPERVISOR,
            false,
            true,
            &Acl::Set(ours.clone())
        ));
        // Neither a root with some other ACL, nor any supervisor folder while the map is fine, nor a bot's root.
        assert!(!interrupted(
            SUPERVISOR,
            POOL,
            SUPERVISOR,
            false,
            true,
            &Acl::Set(ours[..12].to_vec())
        ));
        assert!(!interrupted(
            SUPERVISOR,
            POOL,
            SUPERVISOR,
            false,
            false,
            &Acl::Absent
        ));
        assert!(!interrupted(
            BOT,
            POOL,
            SUPERVISOR,
            true,
            true,
            &Acl::Absent
        ));
        // An ACL that is there but could not be read is no evidence either way.
        assert!(!interrupted(
            SUPERVISOR,
            POOL,
            SUPERVISOR,
            false,
            true,
            &Acl::Unknown
        ));
    }

    #[test]
    fn an_unreadable_or_malformed_map_is_lost_and_a_missing_one_is_not() {
        let dir = std::env::temp_dir().join(format!("tico-groups-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = dir.join(FILE);
        assert_eq!(load(&file), (BTreeMap::new(), false));
        std::fs::write(&file, "{not json").unwrap();
        assert_eq!(load(&file), (BTreeMap::new(), true));
        std::fs::create_dir(dir.join("folder")).unwrap();
        assert!(load(&dir.join("folder")).1, "a file that cannot be read");
        // The loss is marked until a clean scan (found); without the mark a good map is not lost.
        std::fs::remove_file(lost_mark(&file)).unwrap();
        std::fs::write(&file, r#"{"/w/tasks/a/r": 20001, "/w/x": 5}"#).unwrap();
        let (map, lost) = load(&file);
        assert!(!lost);
        assert_eq!(
            map.into_iter().collect::<Vec<_>>(),
            vec![("/w/tasks/a/r".to_string(), 20001)]
        );
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn an_acl_that_cannot_be_read_never_keeps_the_pool_group() {
        assert!(group_has_all(0o775, &Acl::Absent));
        assert!(!group_has_all(0o775, &Acl::Unknown));
    }

    #[test]
    fn a_held_root_whose_acl_cannot_be_read_keeps_a_lost_map_lost() {
        // Left mid-borrow with the map lost: whether it is ours cannot be told without its ACL, so it is not taken,
        // and the scan must not count as clean, or the mark that would recover it later is cleared.
        assert!(!interrupted(
            SUPERVISOR,
            POOL,
            SUPERVISOR,
            false,
            true,
            &Acl::Unknown
        ));
        assert!(unresolved(SUPERVISOR, SUPERVISOR, true, &Acl::Unknown));
        assert!(!unresolved(SUPERVISOR, SUPERVISOR, false, &Acl::Unknown));
        assert!(!unresolved(BOT, SUPERVISOR, true, &Acl::Unknown));
        assert!(!unresolved(SUPERVISOR, SUPERVISOR, true, &Acl::Absent));
        // Nor can it be told when the `.git` probe failed for any reason but a missing entry.
        assert!(!probe_unknown(Some(libc::ENOENT)));
        assert!(probe_unknown(Some(libc::EIO)));
        assert!(probe_unknown(Some(libc::EACCES)));
    }

    #[test]
    fn a_folder_that_cannot_be_listed_keeps_a_lost_map_lost() {
        let denied = || std::io::Error::from(std::io::ErrorKind::PermissionDenied);
        let mut listed = true;
        let none: std::io::Result<Vec<std::io::Result<PathBuf>>> = Err(denied());
        assert!(listing(none, &mut listed).is_empty());
        assert!(!listed, "an unreadable folder counted as empty");
        let mut listed = true;
        let some = vec![Ok(PathBuf::from("/w/a")), Err(denied())];
        assert_eq!(listing(Ok(some), &mut listed), vec![PathBuf::from("/w/a")]);
        assert!(!listed, "an unreadable entry was dropped silently");
        let mut listed = true;
        for kind in [
            std::io::ErrorKind::NotFound,
            std::io::ErrorKind::NotADirectory,
        ] {
            let gone: std::io::Result<Vec<std::io::Result<PathBuf>>> = Err(kind.into());
            assert!(listing(gone, &mut listed).is_empty());
        }
        assert!(listed, "a missing folder or a file holds no roots");
    }

    #[test]
    fn a_user_the_acl_shuts_out_never_gets_in_through_the_shared_group() {
        // A named-user entry is matched before any group: user:10150:--- keeps 10150 out even when it is in the
        // owning group. Keeping that group while the supervisor's ACL replaces the entry would let 10150 in.
        let acl = |user_perm: u16| {
            let mut out = 2u32.to_le_bytes().to_vec();
            for (tag, perm, id) in [
                (0x01u16, 7u16, u32::MAX),
                (0x02, user_perm, 10150),
                (0x04, 7, u32::MAX),
                (0x10, 7, u32::MAX),
                (0x20, 0, u32::MAX),
            ] {
                out.extend(tag.to_le_bytes());
                out.extend(perm.to_le_bytes());
                out.extend(id.to_le_bytes());
            }
            Acl::Set(out)
        };
        assert!(!group_has_all(0o770, &acl(0)));
        assert!(!group_has_all(0o770, &acl(5)));
        assert!(group_has_all(0o770, &acl(7)));
    }

    #[test]
    fn a_root_whose_mode_fails_after_its_acl_still_takes_its_own_group() {
        // The ACL's group entry is rwx once it is on: the pool's group must not keep the root behind it.
        for mode in [0o775, 0o755] {
            let mut root = Fake::new(mode);
            root.refuse_mode = true;
            let before = root.may(TURN, &[POOL]);
            assert!(gate(&mut root, false).is_err());
            assert_eq!((root.uid, root.gid), (BOT, OWN), "mode {mode:o}");
            for (_, turn) in &root.seen {
                assert_eq!(turn & !before, 0, "mode {mode:o}: {:?}", root.seen);
            }
        }
    }

    #[test]
    fn a_lost_map_stays_lost_across_saves_and_restarts_until_a_clean_scan() {
        let dir = std::env::temp_dir().join(format!("tico-groups-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = dir.join(FILE);
        std::fs::write(&file, "{not json").unwrap();
        let (by_path, lost) = load(&file);
        assert!(lost);
        let mut g = Groups {
            file: Some(file.clone()),
            by_path,
            lost,
        };
        // Another root's group is saved, then the runner restarts before the interrupted root is seen.
        g.by_path.insert("/w/tasks/a/r".into(), 20001);
        save(&g).unwrap();
        let (map, lost) = load(&file);
        assert!(lost, "a later save hid the loss");
        assert_eq!(map.len(), 1);
        found(&mut g);
        assert!(!g.lost);
        assert!(!load(&file).1, "a clean scan ends the loss");
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
