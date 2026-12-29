//! `tico-job`: the user a Pool job without Docker runs as (crate::jobs) on a Linux computer that has it. It is in no
//! group but its own, so such a job reaches neither Docker, nor sudo, nor the runner's files, whatever the runner's own
//! user may do.
//!
//! Making the user, its folder and the runner's right to switch to it takes root, so they come with the computer
//! (docs/computers.md). Everything after the switch comes from the system's folders: the runner's own program and tools
//! are in a home folder this user cannot enter. A computer without the user runs its jobs as before.

use std::ffi::{OsStr, OsString};
use std::os::unix::fs::MetadataExt as _;
use std::path::{Path, PathBuf};

use tokio::process::Command;

const NAME: &str = "tico-job";
/// Holds a folder for each job. The user's own, and the runner's group may list it.
const ROOT: &str = "/var/lib/tico-jobs";
const SUDO: &str = "/usr/bin/sudo";
const SYSTEM_PATH: &str = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin";

#[derive(Clone, Debug, PartialEq)]
pub struct JobUser {
    pub uid: u32,
    pub gid: u32,
    pub root: PathBuf,
    pub sudo: PathBuf,
    pub setpriv: PathBuf,
}

impl JobUser {
    /// The user of this computer's jobs; None where it has none, or bot code already runs as another user.
    pub fn detect() -> Option<JobUser> {
        if !cfg!(target_os = "linux") || crate::isolation::enabled() {
            return None;
        }
        let users = std::fs::read_to_string("/etc/passwd").ok()?;
        // SAFETY: geteuid has no preconditions.
        let runner = unsafe { libc::geteuid() };
        let (sudo, setpriv) = (SUDO.into(), crate::isolation::SETPRIV.into());
        Self::find(&users, runner, ROOT.into(), sudo, setpriv)
    }

    /// `users`: the text of /etc/passwd. `runner`: who this process runs as.
    pub fn find(
        users: &str,
        runner: u32,
        root: PathBuf,
        sudo: PathBuf,
        setpriv: PathBuf,
    ) -> Option<JobUser> {
        let mut rows = users.lines().map(|l| l.split(':').collect::<Vec<_>>());
        let row = rows.find(|r| r.len() > 3 && r[0] == NAME)?;
        let (uid, gid) = (row[2].parse().ok()?, row[3].parse().ok()?);
        let folder = std::fs::symlink_metadata(&root).ok()?;
        let there = |p: &Path| crate::env::which(&p.to_string_lossy(), "").is_some();
        let sound = uid > 0
            && gid > 0
            && uid != runner
            && folder.is_dir()
            && folder.uid() == uid
            && there(&sudo)
            && there(&setpriv);
        sound.then_some(JobUser {
            uid,
            gid,
            root,
            sudo,
            setpriv,
        })
    }

    /// `program` as this user with `env` and nothing else, started by `parent` (a program and its first arguments, or
    /// nothing), which still runs as the runner. It starts in `/`: the user may not enter where the runner is.
    pub fn start(
        &self,
        parent: &[OsString],
        env: &[(&str, OsString)],
        program: impl AsRef<OsStr>,
    ) -> Command {
        let group = format!("#{}", self.gid);
        let switch = [self.sudo.as_os_str()]
            .into_iter()
            .chain(["-n", "-u", NAME, "-g", &group, "--"].map(OsStr::new))
            .chain([self.setpriv.as_os_str()])
            .chain(["--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all"].map(OsStr::new))
            .chain(["--", "/usr/bin/env", "-i"].map(OsStr::new))
            .map(OsString::from);
        let set = env.iter().map(|(name, value)| {
            let mut pair = OsString::from(format!("{name}="));
            pair.push(value);
            pair
        });
        let mut argv = parent.iter().cloned().chain(switch).chain(set);
        let mut cmd = Command::new(argv.next().expect("a program to start"));
        cmd.args(argv).arg(program).env_clear().current_dir("/");
        cmd
    }
}

/// `program` as a job's user: `user` where there is one, else who bot code runs as.
pub fn command(user: Option<&JobUser>, program: &str) -> Command {
    let Some(user) = user else {
        return crate::isolation::command(program);
    };
    user.start(
        &[],
        &[("PATH", SYSTEM_PATH.into()), ("HOME", "/".into())],
        program,
    )
}

/// The shell text `body`, which makes the folder `$1`: a job user's is closed to everyone else.
pub fn making(user: Option<&JobUser>, body: &str) -> String {
    let own = user.map_or("", |_| r#"mkdir -p -m 700 "$1" && "#);
    format!("{own}{body}")
}

/// The runner's PATH without what is in its home folder.
pub fn path(path: &str, home: &str) -> String {
    let kept: Vec<&str> = path
        .split(':')
        .filter(|dir| dir.starts_with('/') && (home == "/" || !Path::new(dir).starts_with(home)))
        .collect();
    match kept.is_empty() {
        true => SYSTEM_PATH.into(),
        false => kept.join(":"),
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    /// A job user that is the user of this test, with a `sudo` and a `setpriv` that switch to nobody.
    pub(crate) fn same_user(dir: &Path) -> JobUser {
        let root = dir.join("tico-jobs");
        std::fs::create_dir_all(&root).unwrap();
        let pass = "#!/bin/sh\nwhile [ \"$1\" != -- ]; do shift; done\nshift\nexec \"$@\"\n";
        for name in ["sudo", "setpriv"] {
            crate::util::write_script(&dir.join(name), pass);
        }
        let own = std::fs::metadata(&root).unwrap();
        JobUser {
            uid: own.uid(),
            gid: own.gid(),
            root,
            sudo: dir.join("sudo"),
            setpriv: dir.join("setpriv"),
        }
    }

    #[test]
    fn a_job_user_counts_only_with_its_own_folder_and_never_as_the_runner_or_root() {
        let dir = std::env::temp_dir().join(format!("user-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let me = same_user(&dir);
        let row = |name: &str, uid: u32| format!("root:x:0:0::/:/bin/sh\n{name}:x:{uid}:7::/:/x\n");
        let find = |users: &str, runner: u32, root: &Path| {
            let (sudo, setpriv) = (me.sudo.clone(), me.setpriv.clone());
            JobUser::find(users, runner, root.into(), sudo, setpriv)
        };
        let users = row(NAME, me.uid);
        let found = find(&users, me.uid + 1, &me.root);
        // A test run as root has no user that counts.
        assert_eq!(
            found.map(|u| (u.uid, u.gid)),
            (me.uid > 0).then_some((me.uid, 7))
        );
        let link = dir.join("link");
        std::os::unix::fs::symlink(&me.root, &link).unwrap();
        for (users, runner, root) in [
            (&users, me.uid, &me.root),
            (&users, me.uid + 1, &link),
            (&users, me.uid + 1, &dir.join("none")),
            (&row(NAME, me.uid + 1), me.uid + 2, &me.root),
            (&row(NAME, 0), me.uid + 1, &me.root),
            (&row("tico-jobs", me.uid), me.uid + 1, &me.root),
        ] {
            assert_eq!(find(users, runner, root), None, "{users} {runner} {root:?}");
        }
        std::fs::remove_file(&me.setpriv).unwrap();
        assert_eq!(find(&users, me.uid + 1, &me.root), None);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_jobs_path_leaves_out_the_runners_home() {
        let runners = "/home/acme/.local/bin:/usr/local/bin:bin::/home/acme2/bin:/usr/bin";
        let jobs = "/usr/local/bin:/home/acme2/bin:/usr/bin";
        assert_eq!(path(runners, "/home/acme"), jobs);
        assert_eq!(path("/home/acme/bin", "/home/acme"), SYSTEM_PATH);
        assert_eq!(path("/usr/bin", "/"), "/usr/bin");
    }
}
