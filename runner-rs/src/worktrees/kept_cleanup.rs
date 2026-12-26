//! Best-effort cache clearing for a directory this restore has just moved aside.

use std::ffi::{CStr, CString};
use std::fs::{File, Metadata};
use std::io::{self, Read};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::Path;

use super::{rebuildable_with, LEFT_BEHIND};
use crate::regular_file::SMALL;

/// Pin the source before the rename. A directory found by name after the move could be a replacement.
pub(super) struct KeptCopy {
    task: File,
    holder: File,
    copy: File,
    name: CString,
}

impl KeptCopy {
    pub(super) fn pin(source: &Path, target: &Path, original: &Metadata) -> io::Result<Self> {
        let (task, source_name) = crate::isolation::pinned_parent(source)
            .ok_or_else(|| io::Error::other("could not pin the checkout parent"))?;
        let task = File::from(task);
        let holder = open_child(
            &task,
            &CString::new(LEFT_BEHIND).unwrap(),
            libc::O_DIRECTORY,
        )?;
        let copy = open_child(&task, &source_name, libc::O_DIRECTORY)?;
        let pinned = copy.metadata()?;
        if pinned.dev() != original.dev() || pinned.ino() != original.ino() {
            return Err(replaced());
        }
        let name = CString::new(target.file_name().unwrap().as_bytes())?;
        Ok(Self {
            task,
            holder,
            copy,
            name,
        })
    }

    pub(super) fn clear(self) -> io::Result<()> {
        let task = Dir::new(&self.task, None)?;
        let holder_name = CString::new(LEFT_BEHIND).unwrap();
        let holder = Dir::new(&self.holder, Some((&task, &holder_name)))?;
        let copy = Dir::new(&self.copy, Some((&holder, &self.name)))?;
        let mut budget = 1_000_000;
        sweep(&copy, false, 0, &mut budget)?;
        if copy.remove_empty()? {
            holder.remove_empty()?;
        }
        Ok(())
    }
}

fn replaced() -> io::Error {
    io::Error::other("cleanup directory changed")
}

fn stat_at(parent: &File, name: &CStr) -> io::Result<libc::stat> {
    let mut stat = std::mem::MaybeUninit::uninit();
    // SAFETY: name is NUL-terminated and stat is initialized on success.
    if unsafe {
        libc::fstatat(
            parent.as_raw_fd(),
            name.as_ptr(),
            stat.as_mut_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { stat.assume_init() })
}

fn stat_file(file: &File) -> io::Result<libc::stat> {
    let mut stat = std::mem::MaybeUninit::uninit();
    // SAFETY: stat is initialized on success.
    if unsafe { libc::fstat(file.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { stat.assume_init() })
}

fn same_inode(left: &libc::stat, right: &libc::stat) -> bool {
    left.st_dev == right.st_dev && left.st_ino == right.st_ino
}

fn open_child(parent: &File, name: &CStr, flags: i32) -> io::Result<File> {
    let flags = flags | libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NOFOLLOW | libc::O_NONBLOCK;
    // On Linux a bind mount can point outside the copy without changing st_dev. Fail closed if openat2 is
    // unavailable, since openat plus a device check alone cannot distinguish that mount.
    #[cfg(target_os = "linux")]
    let fd = unsafe {
        let mut how: libc::open_how = std::mem::zeroed();
        how.flags = flags as u64;
        how.resolve = libc::RESOLVE_NO_XDEV | libc::RESOLVE_NO_SYMLINKS;
        libc::syscall(
            libc::SYS_openat2,
            parent.as_raw_fd(),
            name.as_ptr(),
            &how,
            std::mem::size_of_val(&how),
        ) as RawFd
    };
    #[cfg(not(target_os = "linux"))]
    let fd: RawFd = unsafe { libc::openat(parent.as_raw_fd(), name.as_ptr(), flags) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the successful call returned a fresh descriptor.
    let file = unsafe { File::from_raw_fd(fd) };
    if file.metadata()?.dev() != parent.metadata()?.dev() {
        return Err(io::Error::from_raw_os_error(libc::EXDEV));
    }
    Ok(file)
}

struct Dir<'a> {
    file: &'a File,
    identity: libc::stat,
    from: Option<(&'a Dir<'a>, &'a CStr)>,
}

impl<'a> Dir<'a> {
    fn new(file: &'a File, from: Option<(&'a Dir<'a>, &'a CStr)>) -> io::Result<Self> {
        let dir = Self {
            file,
            identity: stat_file(file)?,
            from,
        };
        dir.verify()?;
        Ok(dir)
    }

    fn verify(&self) -> io::Result<()> {
        // Check the names still lead to these directories. Mutations still use the pinned parent, so replacing
        // a checked ancestor after this check cannot redirect an unlink through the replacement.
        if let Some((parent, name)) = self.from {
            parent.verify()?;
            if !same_inode(&self.identity, &stat_at(parent.file, name)?) {
                return Err(replaced());
            }
        }
        Ok(())
    }

    fn remove_empty(&self) -> io::Result<bool> {
        self.verify()?;
        let (parent, name) = self.from.expect("only children can be removed");
        match unlink(parent.file, name, libc::AT_REMOVEDIR) {
            Ok(()) => Ok(true),
            Err(e) if matches!(e.raw_os_error(), Some(libc::ENOTEMPTY | libc::EEXIST)) => Ok(false),
            Err(e) => Err(e),
        }
    }
}

fn unlink(parent: &File, name: &CStr, flags: i32) -> io::Result<()> {
    // SAFETY: name is a single component and parent holds its directory open.
    if unsafe { libc::unlinkat(parent.as_raw_fd(), name.as_ptr(), flags) } == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

struct DirectoryStream(*mut libc::DIR);

impl Drop for DirectoryStream {
    fn drop(&mut self) {
        unsafe { libc::closedir(self.0) };
    }
}

fn entries(dir: &File, budget: &mut usize) -> io::Result<Vec<CString>> {
    // fdopendir takes ownership. The original descriptor remains available for lookup and unlink.
    let fd = unsafe { libc::fcntl(dir.as_raw_fd(), libc::F_DUPFD_CLOEXEC, 0) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    let stream = unsafe { libc::fdopendir(fd) };
    if stream.is_null() {
        let error = io::Error::last_os_error();
        unsafe { libc::close(fd) };
        return Err(error);
    }
    let stream = DirectoryStream(stream);
    let mut names = Vec::new();
    loop {
        // Clear errno to distinguish end of stream from a failed read.
        #[cfg(target_os = "linux")]
        let errno = unsafe { libc::__errno_location() };
        #[cfg(target_os = "macos")]
        let errno = unsafe { libc::__error() };
        unsafe { *errno = 0 };
        let entry = unsafe { libc::readdir(stream.0) };
        if entry.is_null() {
            return if unsafe { *errno } == 0 {
                Ok(names)
            } else {
                Err(io::Error::last_os_error())
            };
        }
        let name = unsafe { CStr::from_ptr((*entry).d_name.as_ptr()) };
        if matches!(name.to_bytes(), b"." | b"..") {
            continue;
        }
        if *budget == 0 {
            return Err(io::Error::other("kept copy traversal limit reached"));
        }
        *budget -= 1;
        names.push(name.to_owned());
    }
}

/// Returns whether a folder in `dir` was removed. An ordinary folder goes only when that is what emptied it: one
/// that was already empty stays.
fn sweep(dir: &Dir<'_>, purge: bool, depth: u32, budget: &mut usize) -> io::Result<bool> {
    let mut removed = false;
    dir.verify()?;
    for name in entries(dir.file, budget)? {
        dir.verify()?;
        let entry = stat_at(dir.file, &name)?;
        if entry.st_dev != dir.identity.st_dev {
            return Err(io::Error::from_raw_os_error(libc::EXDEV));
        }
        if entry.st_mode & libc::S_IFMT == libc::S_IFDIR {
            if !purge && name.as_bytes() == b".git" {
                continue;
            }
            if depth >= 128 {
                return Err(io::Error::other("kept copy depth limit reached"));
            }
            let file = open_child(dir.file, &name, libc::O_DIRECTORY)?;
            let child = Dir::new(&file, Some((dir, &name)))?;
            if !same_inode(&child.identity, &entry) {
                return Err(replaced());
            }
            let purge_child = purge || rebuildable(&name, &file);
            let emptied =
                (purge_child || depth < 6) && sweep(&child, purge_child, depth + 1, budget)?;
            if purge_child || emptied {
                removed |= child.remove_empty()?;
            }
        } else if purge {
            if !same_inode(&entry, &stat_at(dir.file, &name)?) {
                return Err(replaced());
            }
            dir.verify()?;
            unlink(dir.file, &name, 0)?;
        }
    }
    Ok(removed)
}

fn marker(dir: &File, name: &CStr) -> Option<File> {
    let entry = stat_at(dir, name).ok()?;
    if entry.st_mode & libc::S_IFMT != libc::S_IFREG {
        return None;
    }
    let file = open_child(dir, name, 0).ok()?;
    let pinned = stat_file(&file).ok()?;
    (pinned.st_mode & libc::S_IFMT == libc::S_IFREG && same_inode(&pinned, &entry)).then_some(file)
}

fn rebuildable(name: &CStr, dir: &File) -> bool {
    rebuildable_with(
        &name.to_string_lossy(),
        || marker(dir, c"pyvenv.cfg").is_some(),
        || {
            let tag = marker(dir, c"CACHEDIR.TAG")?;
            if tag.metadata().ok()?.len() > SMALL {
                return None;
            }
            let mut bytes = Vec::new();
            tag.take(SMALL + 1).read_to_end(&mut bytes).ok()?;
            (bytes.len() as u64 <= SMALL).then_some(bytes)
        },
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::symlink;

    #[test]
    fn a_cache_detached_after_opening_is_left_alone() {
        let root = std::env::temp_dir().join(format!("tico-kept-copy-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(root.join(".left-behind/repo/node_modules")).unwrap();
        let kept = root.join(".left-behind/repo");
        let cache = kept.join("node_modules");
        fs::write(cache.join("keep"), b"cache").unwrap();
        let outside = root.join("outside");
        fs::create_dir(&outside).unwrap();
        fs::write(outside.join("keep"), b"outside").unwrap();

        let parent = File::open(&kept).unwrap();
        let parent = Dir::new(&parent, None).unwrap();
        let opened = open_child(parent.file, c"node_modules", libc::O_DIRECTORY).unwrap();
        let dir = Dir::new(&opened, Some((&parent, c"node_modules"))).unwrap();
        let detached = root.join("detached");
        fs::rename(&cache, &detached).unwrap();
        symlink(&outside, &cache).unwrap();

        assert!(sweep(&dir, true, 1, &mut 1_000).is_err());
        assert_eq!(fs::read(outside.join("keep")).unwrap(), b"outside");
        assert_eq!(fs::read(detached.join("keep")).unwrap(), b"cache");
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn clearing_checks_that_the_moved_folder_is_the_one_pinned_before_rename() {
        let root = std::env::temp_dir().join(format!("tico-kept-copy-{}", uuid::Uuid::new_v4()));
        let root = {
            fs::create_dir(&root).unwrap();
            root.canonicalize().unwrap()
        };
        let source = root.join("repo");
        let holder = root.join(LEFT_BEHIND);
        let target = holder.join("repo-moved");
        fs::create_dir_all(source.join("node_modules")).unwrap();
        fs::create_dir(&holder).unwrap();
        let pinned = KeptCopy::pin(&source, &target, &source.symlink_metadata().unwrap()).unwrap();

        fs::rename(&source, &target).unwrap();
        fs::rename(&target, &source).unwrap();
        fs::create_dir_all(target.join("node_modules")).unwrap();
        fs::write(target.join("node_modules/keep"), b"replacement").unwrap();

        assert!(pinned.clear().is_err());
        assert_eq!(
            fs::read(target.join("node_modules/keep")).unwrap(),
            b"replacement"
        );
        assert!(source.join("node_modules").is_dir());
        fs::remove_dir_all(&root).unwrap();
    }

    #[cfg(target_os = "linux")]
    const MOUNT_PROBE: &str = "TICO_KEPT_MOUNT_PROBE";

    /// Mounting needs a private mount namespace, so this test runs itself again inside one.
    #[cfg(target_os = "linux")]
    #[test]
    fn clearing_stops_at_a_mount_inside_a_cache() {
        if let Some(root) = std::env::var_os(MOUNT_PROBE) {
            return mounts_survive_clearing(Path::new(&root));
        }
        const NAME: &str =
            "worktrees::kept_cleanup::tests::clearing_stops_at_a_mount_inside_a_cache";
        let user_namespace: &[&str] = &["unshare", "--user", "--map-root-user", "--mount"];
        let as_root: &[&str] = &["sudo", "-n", "unshare", "--mount"];
        let ci = std::env::var_os("CI").is_some();
        // Hosted CI blocks mounts in a user namespace but has sudo without a password.
        let launchers = if ci {
            &[user_namespace, as_root][..]
        } else {
            &[user_namespace][..]
        };
        let launcher = launchers.iter().find(|l| {
            std::process::Command::new(l[0])
                .args(&l[1..])
                .args(["mount", "-t", "tmpfs", "tmpfs", "/mnt"])
                .output()
                .is_ok_and(|o| o.status.success())
        });
        let Some(launcher) = launcher else {
            assert!(!ci, "CI must be able to run the mount boundary test");
            // The test harness hides `eprintln!` from a passing test, but not a direct write to stderr.
            io::Write::write_all(
                &mut io::stderr(),
                format!("SKIPPED {NAME}: this computer allows no private mount namespace\n")
                    .as_bytes(),
            )
            .unwrap();
            return;
        };
        let root = std::env::temp_dir().join(format!("tico-kept-copy-{}", uuid::Uuid::new_v4()));
        for case in ["bind", "tmpfs"] {
            let cache = root.join(case).join("repo/web/node_modules");
            fs::create_dir_all(cache.join("mounted")).unwrap();
            fs::create_dir(root.join(case).join(LEFT_BEHIND)).unwrap();
        }
        fs::create_dir(root.join("outside")).unwrap();
        fs::write(root.join("outside/keep"), b"outside").unwrap();
        let root = root.canonicalize().unwrap();
        let mut probe = std::ffi::OsString::from(format!("{MOUNT_PROBE}="));
        probe.push(&root);
        let output = std::process::Command::new(launcher[0])
            .args(&launcher[1..])
            .arg("env")
            .arg(probe)
            .arg(std::env::current_exe().unwrap())
            .args([NAME, "--exact", "--nocapture"])
            .output()
            .unwrap();
        let said = format!(
            "{}{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        let kept = fs::read(root.join("outside/keep"));
        fs::remove_dir_all(&root).unwrap();
        assert!(output.status.success(), "{said}");
        // A renamed test would match no filter and still exit successfully.
        assert!(said.contains("1 passed"), "{said}");
        assert_eq!(kept.unwrap(), b"outside");
    }

    #[cfg(target_os = "linux")]
    fn mounts_survive_clearing(root: &Path) {
        for case in ["bind", "tmpfs"] {
            let source = root.join(case).join("repo");
            let target = root.join(case).join(LEFT_BEHIND).join("repo-moved");
            let mounted = source.join("web/node_modules/mounted");
            let mut mount = std::process::Command::new("mount");
            if case == "bind" {
                mount.arg("--bind").arg(root.join("outside"));
            } else {
                mount.args(["-t", "tmpfs", "tmpfs"]);
            }
            assert!(mount.arg(&mounted).status().unwrap().success(), "{case}");
            if case == "tmpfs" {
                fs::write(mounted.join("keep"), b"outside").unwrap();
            }
            // Only the bind mount shares the device, so a device check alone would miss it.
            assert_eq!(
                mounted.metadata().unwrap().dev() == source.metadata().unwrap().dev(),
                case == "bind"
            );

            let pinned =
                KeptCopy::pin(&source, &target, &source.symlink_metadata().unwrap()).unwrap();
            fs::rename(&source, &target).unwrap();
            let error = pinned.clear().unwrap_err();
            assert_eq!(error.raw_os_error(), Some(libc::EXDEV), "{case}: {error}");
            assert_eq!(
                fs::read(target.join("web/node_modules/mounted/keep")).unwrap(),
                b"outside",
                "{case}"
            );
        }
    }
}
