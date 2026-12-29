//! What a harness process kept between turns shares (hosts/pi.rs Pool and crate::keeper): how long one may sit
//! idle, and the revocable credential it reads. The process reads `HUB_TOKEN=tico-file:<home>/lease-token`, a file rewritten with each turn's
//! attempt token and blanked when the turn ends, so a process kept between turns holds no live token.

use std::path::{Path, PathBuf};
use std::time::Duration;

/// How long pi's kept process may sit idle (hosts/pi.rs Pool). Claude, Codex and Antigravity are kept by
/// crate::keeper, for T3's two minutes.
pub const IDLE: Duration = Duration::from_secs(900);

/// What each attempt's environment gives a kept process that is not compared for its reuse: the hub token (read from
/// the token file) and the attempt's scope stem (crate::turn_limits, set for every attempt where turns are limited: the
/// process stays in the scope it was started in, `turn_limits::launch_unit`).
pub const PER_ATTEMPT: [&str; 2] = ["HUB_TOKEN", crate::turn_limits::SCOPE_ENV];

/// A new folder under `dir` for one kept process's token file: the bot may traverse it, never write it.
pub fn folder(dir: &Path) -> Result<PathBuf, String> {
    use std::os::unix::fs::PermissionsExt;
    let home = dir.join(uuid::Uuid::new_v4().simple().to_string());
    std::fs::create_dir_all(&home).map_err(|e| format!("could not make a token folder: {e}"))?;
    let mode = if crate::isolation::enabled() {
        0o711
    } else {
        0o700
    };
    for path in [dir, home.as_path()] {
        if !std::fs::symlink_metadata(path)
            .map_err(|e| e.to_string())?
            .is_dir()
        {
            return Err("token folders must not be symbolic links".into());
        }
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
            .map_err(|e| format!("could not prepare a token folder: {e}"))?;
    }
    Ok(home)
}

/// Removes the token folders a runner that was killed left under `dir`, each still holding its attempt's token. Only
/// before this runner keeps any process: every folder there is an earlier runner's.
pub fn sweep(dir: &Path) {
    match std::fs::symlink_metadata(dir) {
        Ok(m) if m.is_dir() => {}
        _ => return,
    }
    if let Err(e) = std::fs::remove_dir_all(dir) {
        crate::util::log(&format!(
            "Tico runner: could not remove the token files an earlier runner left ({e})"
        ));
    }
}

/// Write the token file, owned by `owner` (a leased turn user) in place of the bot user: false when it could not be
/// (the old one stays), and the log says why.
pub fn write_token_for(path: &Path, token: &str, owner: Option<(u32, u32)>) -> bool {
    let written = write_token(path, token, owner);
    if let Err(e) = &written {
        crate::util::log(&format!(
            "Tico runner: could not write a kept process's token file ({e})"
        ));
    }
    written.is_ok()
}

/// `write_token_for` without the log line, which a drop must not write: printing can panic.
fn write_token(path: &Path, token: &str, owner: Option<(u32, u32)>) -> std::io::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    let tmp = path.with_extension(format!("{}.tmp", uuid::Uuid::new_v4().simple()));
    let written = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)
        .and_then(|mut f| {
            f.write_all(token.as_bytes())?;
            match owner {
                // SAFETY: fchown on a descriptor this process owns.
                Some((uid, gid))
                    if unsafe { libc::fchown(std::os::fd::AsRawFd::as_raw_fd(&f), uid, gid) }
                        != 0 =>
                {
                    Err(std::io::Error::last_os_error())
                }
                Some(_) => Ok(()),
                None => crate::isolation::chown_file(&f),
            }
        })
        .and_then(|_| std::fs::rename(&tmp, path));
    let _ = std::fs::remove_file(&tmp);
    written
}

/// A kept process's token file, `<folder>/lease-token`, which it reads HUB_TOKEN from (`hub_token`): lent each attempt's
/// token and revoked (blanked) when the attempt is over or the process is stopped. Revoking fails closed: when the file
/// cannot be blanked it is removed, and the process must be killed at once. Dropped with a token still in it, it is
/// revoked, so an early return or a panic leaves no live token where something may still read it.
pub struct LeaseToken {
    folder: PathBuf,
    path: PathBuf,
    owner: Option<(u32, u32)>,
    grace: Duration,
}

impl LeaseToken {
    /// The token file in `folder`, written for `owner` (write_token_for); `grace` is what a stop may give the process
    /// once the file is blanked. Nothing is written yet.
    pub fn new(folder: PathBuf, owner: Option<(u32, u32)>, grace: Duration) -> Self {
        let path = folder.join("lease-token");
        Self {
            folder,
            path,
            owner,
            grace,
        }
    }

    pub fn folder(&self) -> &Path {
        &self.folder
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// HUB_TOKEN for a process that reads the token from this file.
    pub fn hub_token(&self) -> String {
        format!("tico-file:{}", self.path.display())
    }

    /// Write `token` into the file: false when it could not be (what was there stays).
    pub fn lend(&self, token: &str) -> bool {
        write_token_for(&self.path, token, self.owner)
    }

    /// Blank the file, else remove it. The grace a stop may give the process that reads it: `grace` once blanked,
    /// none when it could not be, so the process is killed before it can read the token again. Revoking again does
    /// the same.
    pub fn revoke(&self) -> Duration {
        if write_token_for(&self.path, "", self.owner) {
            return self.grace;
        }
        let _ = std::fs::remove_file(&self.path);
        Duration::ZERO
    }
}

impl Drop for LeaseToken {
    /// A file that may still hold a token is blanked, else removed, without a word: a drop during a panic must not
    /// panic again by printing. Only one known to be blank, or gone with its folder, is left as it is.
    fn drop(&mut self) {
        match std::fs::metadata(&self.path) {
            Ok(m) if m.len() == 0 => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            _ => {
                if write_token(&self.path, "", self.owner).is_err() {
                    let _ = std::fs::remove_file(&self.path);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn folder(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "tico-lease-{name}-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn a_starting_runner_removes_the_tokens_a_killed_one_left() {
        let dir = folder("sweep");
        let tokens = dir.join("pi");
        let lease = LeaseToken::new(super::folder(&tokens).unwrap(), None, Duration::ZERO);
        assert!(lease.lend("attempt-token"));
        // A killed runner drops nothing.
        std::mem::forget(lease);
        sweep(&tokens);
        assert!(!tokens.exists());
        sweep(&tokens);
        // A link in its place is not followed.
        let elsewhere = dir.join("elsewhere");
        std::fs::create_dir_all(elsewhere.join("work")).unwrap();
        std::os::unix::fs::symlink(&elsewhere, &tokens).unwrap();
        sweep(&tokens);
        assert!(elsewhere.join("work").exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_revoked_lease_is_blank_and_gives_its_grace_each_time() {
        let dir = folder("revoke");
        let lease = LeaseToken::new(dir.clone(), None, Duration::from_secs(5));
        assert!(lease.lend("attempt-token"));
        assert_eq!(
            std::fs::read_to_string(lease.path()).unwrap(),
            "attempt-token"
        );
        assert_eq!(lease.revoke(), Duration::from_secs(5));
        assert_eq!(std::fs::read_to_string(lease.path()).unwrap(), "");
        assert_eq!(lease.revoke(), Duration::from_secs(5));
        assert_eq!(std::fs::read_to_string(lease.path()).unwrap(), "");
        assert_eq!(
            lease.hub_token(),
            format!("tico-file:{}", dir.join("lease-token").display())
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A file that cannot be blanked (here a folder in its place) gives no grace: the process is killed at once.
    #[test]
    fn a_lease_that_cannot_be_blanked_gives_no_grace() {
        let dir = folder("stuck");
        let lease = LeaseToken::new(dir.clone(), None, Duration::from_secs(5));
        std::fs::create_dir_all(lease.path().join("in-the-way")).unwrap();
        assert_eq!(lease.revoke(), Duration::ZERO);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_lease_dropped_with_a_token_in_it_is_revoked() {
        let dir = folder("drop");
        let path = {
            let lease = LeaseToken::new(dir.clone(), None, Duration::from_secs(5));
            assert!(lease.lend("attempt-token"));
            lease.path().to_path_buf()
        };
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "");
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Dropped with a token it cannot blank (written for an owner this runner may not give files to), the file goes.
    #[test]
    fn a_dropped_lease_that_cannot_be_blanked_is_removed() {
        let dir = folder("drop-stuck");
        let path = dir.join("lease-token");
        std::fs::write(&path, "attempt-token").unwrap();
        drop(LeaseToken::new(
            dir.clone(),
            Some((0, 0)),
            Duration::from_secs(5),
        ));
        // SAFETY: geteuid only reads this process's user.
        if unsafe { libc::geteuid() } == 0 {
            // Root may give the file to root, so it is blanked instead.
            assert_eq!(std::fs::read_to_string(&path).unwrap(), "");
        } else {
            assert!(
                !path.exists(),
                "the token file goes when it cannot be blanked"
            );
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Its folder removed first (a process's own cleanup), a dropped lease writes nothing back.
    #[test]
    fn a_lease_dropped_after_its_folder_writes_nothing() {
        let dir = folder("gone");
        let lease = LeaseToken::new(dir.clone(), None, Duration::from_secs(5));
        assert!(lease.lend("attempt-token"));
        std::fs::remove_dir_all(&dir).unwrap();
        drop(lease);
        assert!(!dir.exists());
    }
}
