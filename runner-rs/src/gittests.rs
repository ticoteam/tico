//! Contract scenarios from runner_support/tests/test_worktrees.py, test_task_sessions.py, test_shared_bots.py and
//! test_fetch_repository.py, with real git against local bare repositories (no GitHub, no network).

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use crate::env::Env;
use crate::util::text_of;
use crate::{execute, fetchrepo, sessions, worktrees};

pub(crate) struct Tmp(pub(crate) PathBuf);

impl Tmp {
    pub(crate) fn new() -> Tmp {
        let dir = std::env::temp_dir().join(format!("tico-git-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        Tmp(dir.canonicalize().unwrap())
    }
}

impl Drop for Tmp {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// Git for setting fixtures up, with no user or system config.
pub(crate) fn sh(dir: &Path, args: &[&str]) -> String {
    let out = std::process::Command::new("git")
        .args([
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "init.defaultBranch=main",
            "-c",
            "commit.gpgsign=false",
        ])
        .args(args)
        .current_dir(dir)
        .env_clear()
        .env("PATH", "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin")
        .env("HOME", dir)
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "git {args:?}: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    String::from_utf8_lossy(&out.stdout).trim().to_string()
}

/// A turn's environment as the runner gives git: helper-style config (so no machine config is read) that
/// carries the bot's identity, plus the identity variables a turn sets.
pub(crate) fn turn_env(home: &Path, extra: &[(&str, &str)]) -> Env {
    let mut env = Env::new();
    env.insert(
        "PATH".into(),
        "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin".into(),
    );
    env.insert("HOME".into(), home.display().to_string());
    let mut pairs = vec![
        ("user.name", "Ops Bot"),
        ("user.email", "ops@bots.invalid"),
        ("commit.gpgsign", "false"),
    ];
    pairs.extend_from_slice(extra);
    env.insert("GIT_CONFIG_COUNT".into(), pairs.len().to_string());
    for (i, (k, v)) in pairs.iter().enumerate() {
        env.insert(format!("GIT_CONFIG_KEY_{i}"), k.to_string());
        env.insert(format!("GIT_CONFIG_VALUE_{i}"), v.to_string());
    }
    for role in ["AUTHOR", "COMMITTER"] {
        env.insert(format!("GIT_{role}_NAME"), "Ops Bot".into());
        env.insert(format!("GIT_{role}_EMAIL"), "ops@bots.invalid".into());
    }
    env
}

/// A bare remote with one commit on main, and a working clone of it at `seed`.
fn remote(root: &Path, name: &str) -> (PathBuf, PathBuf) {
    let bare = root.join(format!("{name}.git"));
    sh(
        root,
        &["init", "--bare", "-q", "-b", "main", bare.to_str().unwrap()],
    );
    let seed = root.join(format!("{name}-seed"));
    sh(
        root,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            seed.to_str().unwrap(),
        ],
    );
    std::fs::write(seed.join("AGENT.md"), "# Ops\n").unwrap();
    sh(&seed, &["add", "-A"]);
    sh(&seed, &["commit", "-qm", "start"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    (bare, seed)
}

fn commit_and_push(seed: &Path, file: &str, text: &str) {
    sh(seed, &["pull", "-q", "--rebase"]);
    std::fs::write(seed.join(file), text).unwrap();
    sh(seed, &["add", "-A"]);
    sh(seed, &["commit", "-qm", &format!("elsewhere: {file}")]);
    sh(seed, &["push", "-q", "origin", "HEAD:main"]);
}

// Run these permission contracts only in a disposable Linux container, as root with
// TICO_RUNNER_BOT_UID=10003 TICO_RUNNER_BOT_GID=10002. They never touch an installed runner.
#[cfg(target_os = "linux")]
#[tokio::test]
#[ignore = "requires a disposable Linux two-user environment"]
async fn isolated_workspace_git_reuses_restored_metadata_and_creates_new_metadata_as_the_bot() {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    assert_eq!(unsafe { libc::geteuid() }, 0);
    assert_eq!(crate::isolation::identity(), Some((10003, 10002)));
    let tmp = Tmp::new();
    let (bare, _) = remote(&tmp.0, "bot-ops");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "--no-hardlinks",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let old = sessions::path_for(&projects, "ops", "old");
    std::fs::create_dir_all(old.parent().unwrap()).unwrap();
    sh(
        &main,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico-session/old",
            old.to_str().unwrap(),
            "origin/main",
        ],
    );
    sh(&old, &["branch", "--set-upstream-to=origin/main"]);
    sh(&old, &["fetch", "-q"]);
    let old_fetch = main.join(".git/worktrees/old/FETCH_HEAD");
    assert_eq!(
        old_fetch.metadata().unwrap().uid(),
        0,
        "restored supervisor-owned metadata"
    );

    let private = tmp.0.join("runner.json");
    std::fs::write(&private, "private fixture").unwrap();
    std::fs::set_permissions(&private, std::fs::Permissions::from_mode(0o600)).unwrap();
    std::os::unix::fs::symlink(&private, main.join(".git/private-link")).unwrap();
    // This local remote stands in for GitHub; local upload-pack must run as its owner.
    crate::isolation::adopt(&[bare.clone()]);
    let mirror = tmp.0.join("mirror.git");
    std::fs::create_dir(&mirror).unwrap();
    let env = turn_env(&tmp.0, &[]);
    assert_eq!(
        sessions::ensure(&main, &old, "old", &env).await.unwrap(),
        ("origin/main".into(), "".into())
    );
    assert_eq!(old_fetch.metadata().unwrap().uid(), 10003);
    assert_eq!(
        old.metadata().unwrap().uid(),
        10003,
        "the existing-return path adopts the checkout too"
    );
    assert_eq!(sessions::sync_shared(&old, &env).await, "");
    assert_eq!(
        old_fetch.metadata().unwrap().uid(),
        10003,
        "fetch does not recreate supervisor metadata"
    );

    let new = sessions::path_for(&projects, "ops", "new");
    assert_eq!(
        sessions::ensure(&main, &new, "new", &env).await.unwrap().1,
        ""
    );
    let write = crate::gitrun::run_as_bot(
        &[
            "/bin/sh".into(),
            "-c".into(),
            "mkdir memory && printf lesson > memory/lesson.md".into(),
        ],
        &env,
        Some(&new),
        10,
    )
    .await
    .unwrap();
    assert!(write.ok(), "{}", write.stderr);
    assert_eq!(sessions::finish(&new, "run", &env, &[], true).await, "");
    for file in [
        "worktrees/new/index",
        "worktrees/new/FETCH_HEAD",
        "logs/refs/heads/tico-session/new",
    ] {
        assert_eq!(
            main.join(".git").join(file).metadata().unwrap().uid(),
            10003,
            "{file}"
        );
    }
    assert_eq!(
        private.metadata().unwrap().uid(),
        0,
        "adoption never follows a symlink into private state"
    );
    let denied = crate::gitrun::run_as_bot(
        &["cat".into(), private.display().to_string()],
        &env,
        None,
        10,
    )
    .await
    .unwrap();
    assert!(
        !denied.ok(),
        "the supervisor's registration remains private"
    );
    let mirror_stamp = mirror.join("supervisor-stamp");
    let command = vec!["touch".into(), mirror_stamp.display().to_string()];
    assert!(crate::gitrun::run(&command, &env, None, 10)
        .await
        .unwrap()
        .ok());
    assert_eq!(
        mirror_stamp.metadata().unwrap().uid(),
        0,
        "mirror commands keep the supervisor identity"
    );
    let foreign = projects.join("foreign");
    std::fs::create_dir(&foreign).unwrap();
    std::os::unix::fs::symlink(&mirror, foreign.join(".git")).unwrap();
    assert!(
        !sessions::ensure(&foreign, &tmp.0.join("outside"), "foreign", &env)
            .await
            .unwrap()
            .1
            .is_empty()
    );
    assert_eq!(
        mirror.metadata().unwrap().uid(),
        0,
        "an external gitdir is never adopted"
    );
}

#[cfg(target_os = "linux")]
#[tokio::test]
#[ignore = "requires a disposable Linux two-user environment"]
async fn isolated_workspace_locks_and_checkout_proofs_are_bot_owned_without_replacing_lock_inodes()
{
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    assert_eq!(unsafe { libc::geteuid() }, 0);
    assert_eq!(crate::isolation::identity(), Some((10003, 10002)));
    let tmp = Tmp::new();
    let folder = tmp.0.join("tasks/.locks");
    std::fs::create_dir_all(&folder).unwrap();
    let key = &crate::gitrun::sha256_hex(b"task")[..2];
    let lock = folder.join(key);
    std::fs::write(&lock, "").unwrap();
    std::fs::set_permissions(&lock, std::fs::Permissions::from_mode(0o644)).unwrap();
    let inode = lock.metadata().unwrap().ino();
    let held = worktrees::locked(&tmp.0, "task").await.unwrap();
    assert_eq!(lock.metadata().unwrap().uid(), 10003);
    assert_eq!(lock.metadata().unwrap().ino(), inode);
    assert_eq!(
        lock.metadata().unwrap().mode() & 0o777,
        0o644,
        "the inode changes owner, not mode"
    );
    let env = turn_env(&tmp.0, &[]);
    let argv = vec![
        "flock".into(),
        "-n".into(),
        lock.display().to_string(),
        "true".into(),
    ];
    assert!(
        !crate::gitrun::run_as_bot(&argv, &env, None, 10)
            .await
            .unwrap()
            .ok(),
        "the bot opens the same locked inode"
    );
    drop(held);
    assert!(crate::gitrun::run_as_bot(&argv, &env, None, 10)
        .await
        .unwrap()
        .ok());
    drop(worktrees::locked(&tmp.0, "fresh-task").await.unwrap());
    assert_eq!(
        folder
            .join(&crate::gitrun::sha256_hex(b"fresh-task")[..2])
            .metadata()
            .unwrap()
            .uid(),
        10003
    );

    let proof = json!({"schema":1,"link_id":"link","phase":"ready"})
        .as_object()
        .unwrap()
        .clone();
    worktrees::write_marker(&tmp.0, &proof).unwrap();
    let marker = tmp
        .0
        .join("tasks/.checkout-state")
        .join(format!("{}.json", crate::gitrun::sha256_hex(b"link")));
    assert_eq!(marker.metadata().unwrap().uid(), 10003);
    assert_eq!(marker.metadata().unwrap().mode() & 0o777, 0o600);
    assert!(crate::gitrun::run_as_bot(
        &["cat".into(), marker.display().to_string()],
        &env,
        None,
        10
    )
    .await
    .unwrap()
    .ok());
    let private = tmp.0.join("private");
    std::fs::write(&private, "private").unwrap();
    std::os::unix::fs::symlink(
        &private,
        folder.join(&crate::gitrun::sha256_hex(b"malicious")[..2]),
    )
    .unwrap();
    assert!(worktrees::locked(&tmp.0, "malicious").await.is_err());
    assert_eq!(
        private.metadata().unwrap().uid(),
        0,
        "a lock symlink never changes private ownership"
    );
}

/// Leave `path` as an older runner did (owner and mode), and return what it holds for the unchanged-bytes check.
#[cfg(target_os = "linux")]
fn seed_owner(path: &Path, uid: u32, mode: u32) -> Vec<u8> {
    use std::os::unix::fs::PermissionsExt;
    std::os::unix::fs::lchown(path, Some(uid), Some(uid)).unwrap();
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).unwrap();
    if path.is_file() {
        std::fs::read(path).unwrap()
    } else {
        vec![]
    }
}

#[cfg(target_os = "linux")]
fn owner_mode(path: &Path) -> (u32, u32) {
    use std::os::unix::fs::MetadataExt;
    let m = path.symlink_metadata().unwrap();
    (m.uid(), m.mode() & 0o7777)
}

// A customer's 0.3.46 leftovers: checkout proofs the supervisor wrote as ticorun (10002), 0600 in a 0700 folder.
#[cfg(target_os = "linux")]
#[tokio::test]
#[ignore = "requires a disposable Linux two-user environment"]
async fn isolated_existing_checkout_proofs_go_to_the_bot_and_links_in_their_folder_change_nothing_outside(
) {
    assert_eq!(unsafe { libc::geteuid() }, 0);
    assert_eq!(crate::isolation::identity(), Some((10003, 10002)));
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let folder = tmp.0.join("tasks/.checkout-state");
    std::fs::create_dir_all(&folder).unwrap();
    seed_owner(&tmp.0.join("tasks"), 10002, 0o755);
    let marker = folder.join(format!("{}.json", crate::gitrun::sha256_hex(b"old-link")));
    std::fs::write(
        &marker,
        r#"{"link_id":"old-link","phase":"checkout_complete","schema":1}"#,
    )
    .unwrap();
    let bytes = seed_owner(&marker, 10002, 0o600);
    seed_owner(&folder, 10002, 0o700);
    let private = tmp.0.join("runner.json");
    std::fs::write(&private, "private fixture").unwrap();
    seed_owner(&private, 0, 0o600);
    std::fs::hard_link(&private, folder.join("alias.json")).unwrap();
    let linked = tmp.0.join("supervisor-dir");
    std::fs::create_dir(&linked).unwrap();
    seed_owner(&linked, 0, 0o700);
    std::os::unix::fs::symlink(&linked, folder.join("escape.json")).unwrap();
    let cat = |p: &Path| vec!["cat".to_string(), p.display().to_string()];
    assert!(
        !crate::gitrun::run_as_bot(&cat(&marker), &env, None, 10)
            .await
            .unwrap()
            .ok(),
        "the 0.3.46 layout the bot could not read"
    );

    // A heartbeat's worktree pass, before any link is read.
    worktrees::adopt_task_states(&tmp.0);
    assert_eq!(owner_mode(&folder), (10003, 0o700));
    assert_eq!(owner_mode(&marker), (10003, 0o600));
    assert_eq!(
        std::fs::read(&marker).unwrap(),
        bytes,
        "ownership changes, the proof does not"
    );
    let read = crate::gitrun::run_as_bot(&cat(&marker), &env, None, 10)
        .await
        .unwrap();
    assert!(
        read.ok() && read.stdout.contains("checkout_complete"),
        "{}",
        read.stderr
    );
    assert_eq!(
        worktrees::read_marker(&tmp.0, "old-link").unwrap().unwrap()["phase"],
        "checkout_complete"
    );
    assert_eq!(
        owner_mode(&private),
        (0, 0o600),
        "a foreign hard link in the folder grants nothing"
    );
    assert!(!crate::gitrun::run_as_bot(&cat(&private), &env, None, 10)
        .await
        .unwrap()
        .ok());
    assert_eq!(
        owner_mode(&linked),
        (0, 0o700),
        "a symlink in the folder is never followed"
    );
    assert_eq!(
        owner_mode(&folder.join("escape.json")).0,
        0,
        "nor handed over itself"
    );

    // The bot's `hub worktree setup` replaces a proof the way `write_marker` does: temp file, then rename.
    let replace = format!(
        "printf %s '{{\"schema\":1}}' > {0}.tmp && mv {0}.tmp {0}",
        marker.display()
    );
    let replaced =
        crate::gitrun::run_as_bot(&["/bin/sh".into(), "-c".into(), replace], &env, None, 10)
            .await
            .unwrap();
    assert!(replaced.ok(), "{}", replaced.stderr);

    // A proof the supervisor writes later, beside one still left as 10002, hands both over.
    let other = folder.join(format!("{}.json", crate::gitrun::sha256_hex(b"other-link")));
    std::fs::write(&other, r#"{"schema":1}"#).unwrap();
    seed_owner(&other, 10002, 0o600);
    seed_owner(&folder, 10002, 0o700);
    let proof = json!({"schema":1,"link_id":"new-link","phase":"ready"})
        .as_object()
        .unwrap()
        .clone();
    worktrees::write_marker(&tmp.0, &proof).unwrap();
    assert_eq!(owner_mode(&folder), (10003, 0o700));
    assert_eq!(owner_mode(&other), (10003, 0o600));
    assert_eq!(owner_mode(&private), (0, 0o600));
}

// Tico Team 0.3.46 leftovers: per-task locks (tasks/.locks/<sha[:2]>) made as ticorun, 644 in a 755 folder,
// which the bot's `hub worktree` could not open. The same inodes go to the bot, a held lock stays held.
#[cfg(target_os = "linux")]
#[tokio::test]
#[ignore = "requires a disposable Linux two-user environment"]
async fn isolated_existing_task_locks_go_to_the_bot_without_replacing_inodes_or_following_links() {
    use std::os::unix::fs::MetadataExt;
    assert_eq!(unsafe { libc::geteuid() }, 0);
    assert_eq!(crate::isolation::identity(), Some((10003, 10002)));
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let folder = tmp.0.join("tasks/.locks");
    std::fs::create_dir_all(&folder).unwrap();
    seed_owner(&tmp.0.join("tasks"), 10002, 0o755);
    let lock_for = |task: &str| folder.join(&crate::gitrun::sha256_hex(task.as_bytes())[..2]);
    let (held, idle) = (lock_for("held-task"), lock_for("idle-task"));
    assert_ne!(held, idle);
    for lock in [&held, &idle] {
        std::fs::write(lock, "").unwrap();
        seed_owner(lock, 10002, 0o644);
    }
    seed_owner(&folder, 10002, 0o755);
    let private = tmp.0.join("runner.json");
    std::fs::write(&private, "private fixture").unwrap();
    seed_owner(&private, 0, 0o600);
    std::fs::hard_link(&private, folder.join("zz-alias")).unwrap();
    let linked = tmp.0.join("supervisor-dir");
    std::fs::create_dir(&linked).unwrap();
    seed_owner(&linked, 0, 0o700);
    std::os::unix::fs::symlink(&linked, folder.join("zz-escape")).unwrap();
    let open = |lock: &Path| {
        vec![
            "/bin/sh".to_string(),
            "-c".into(),
            format!("exec 9>>{} && flock -n 9", lock.display()),
        ]
    };
    assert!(
        !crate::gitrun::run_as_bot(&open(&idle), &env, None, 10)
            .await
            .unwrap()
            .ok(),
        "the 0.3.46 layout the bot could not open"
    );
    let inodes = (
        held.metadata().unwrap().ino(),
        idle.metadata().unwrap().ino(),
    );

    // The supervisor holds one task's lock while a heartbeat adopts the folder.
    let guard = worktrees::locked(&tmp.0, "held-task").await.unwrap();
    worktrees::adopt_task_states(&tmp.0);
    assert_eq!(
        (
            held.metadata().unwrap().ino(),
            idle.metadata().unwrap().ino()
        ),
        inodes,
        "no lock inode is replaced"
    );
    for lock in [&held, &idle] {
        assert_eq!(owner_mode(lock), (10003, 0o644), "{lock:?}");
    }
    assert_eq!(owner_mode(&folder), (10003, 0o755));
    assert!(
        !crate::gitrun::run_as_bot(&open(&held), &env, None, 10)
            .await
            .unwrap()
            .ok(),
        "a held lock stays held for the bot"
    );
    assert!(
        crate::gitrun::run_as_bot(&open(&idle), &env, None, 10)
            .await
            .unwrap()
            .ok(),
        "the bot opens and takes an idle lock"
    );
    drop(guard);
    assert!(crate::gitrun::run_as_bot(&open(&held), &env, None, 10)
        .await
        .unwrap()
        .ok());
    assert_eq!(
        owner_mode(&private),
        (0, 0o600),
        "a foreign hard link in the folder grants nothing"
    );
    assert_eq!(
        owner_mode(&linked),
        (0, 0o700),
        "a symlink in the folder is never followed"
    );

    // Taking a lock adopts the folder too, not only the lock it opens.
    let other = lock_for("other-task");
    std::fs::write(&other, "").unwrap();
    seed_owner(&other, 10002, 0o644);
    seed_owner(&folder, 10002, 0o755);
    drop(worktrees::locked(&tmp.0, "held-task").await.unwrap());
    assert_eq!(owner_mode(&folder), (10003, 0o755));
    assert_eq!(owner_mode(&other), (10003, 0o644));
    assert_eq!(owner_mode(&private), (0, 0o600));
}

// A customer's 0.3.46 leftovers: a managed base clone (repos/<name>/.git, its config and tico-managed) owned by
// ticorun, directories 755, files 644. Refreshing it hands it to the bot, whose worktree add and
// mark_managed (repositories.rs) then work.
#[cfg(target_os = "linux")]
#[tokio::test]
#[ignore = "requires a disposable Linux two-user environment"]
async fn isolated_existing_base_clone_left_by_the_supervisor_group_is_refreshed_and_used_by_the_bot(
) {
    assert_eq!(unsafe { libc::geteuid() }, 0);
    assert_eq!(crate::isolation::identity(), Some((10003, 10002)));
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (mirror, seed) = remote(&tmp.0, "app");
    let base = tmp
        .0
        .join("repos")
        .join(crate::repositories::base_folder("acme/app"));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            "--no-hardlinks",
            mirror.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    sh(&base, &["remote", "rename", "origin", "tico-mirror"]);
    sh(
        &base,
        &["remote", "add", "origin", "https://github.com/acme/app.git"],
    );
    sh(
        &base,
        &[
            "fetch",
            "-q",
            "tico-mirror",
            "+refs/heads/main:refs/remotes/origin/main",
        ],
    );
    std::fs::write(
        base.join(".git/tico-managed"),
        r#"{"full_name": "acme/app"}"#,
    )
    .unwrap();
    commit_and_push(&seed, "later.md", "newer than the base clone\n");
    let entries = |root: &Path| -> Vec<(PathBuf, bool)> {
        let output = std::process::Command::new("find")
            .arg(root)
            .args([
                "-type", "d", "-printf", "d %p\n", "-o", "-type", "f", "-printf", "f %p\n",
            ])
            .output()
            .unwrap();
        String::from_utf8(output.stdout)
            .unwrap()
            .lines()
            .map(|l| (PathBuf::from(&l[2..]), l.starts_with('d')))
            .collect()
    };
    let mut before = vec![];
    for (path, dir) in entries(&base) {
        let mode = if dir { 0o755 } else { 0o644 };
        let bytes = seed_owner(&path, 10002, mode);
        before.push((
            path.clone(),
            path.metadata()
                .map(|m| std::os::unix::fs::MetadataExt::ino(&m))
                .unwrap(),
            mode,
            bytes,
        ));
    }
    let mark = format!("test ! -L .git/tico-managed && printf %s '{{\"full_name\": \"acme/app\"}}' > .git/tico-managed");
    let mark = vec!["/bin/sh".to_string(), "-c".into(), mark];
    assert!(
        !crate::gitrun::run_as_bot(&mark, &env, Some(&base), 10)
            .await
            .unwrap()
            .ok(),
        "the 0.3.46 layout mark_managed failed on"
    );

    let mut repo = json!({"full_name": "acme/app", "default_branch": "main"})
        .as_object()
        .unwrap()
        .clone();
    let (path, branch) = crate::repositories::worktree_base(&tmp.0, &mut repo, &env)
        .await
        .unwrap();
    assert_eq!((path.as_path(), branch.as_str()), (base.as_path(), "main"));
    for (path, _) in entries(&base) {
        assert_eq!(owner_mode(&path).0, 10003, "{path:?}");
    }
    for (path, inode, mode, bytes) in &before {
        // Git replaces the refs and config it updates; every inode the refresh only adopted keeps its mode.
        if path
            .metadata()
            .is_ok_and(|m| std::os::unix::fs::MetadataExt::ino(&m) == *inode)
        {
            assert_eq!(owner_mode(path).1, *mode, "{path:?}");
            if path.symlink_metadata().is_ok_and(|m| m.is_file())
                && path.components().any(|c| c.as_os_str() == "objects")
            {
                assert_eq!(&std::fs::read(path).unwrap(), bytes, "{path:?}");
            }
        }
    }
    let (mirror_owner, _) = owner_mode(&mirror);
    assert_eq!(
        mirror_owner, 0,
        "the computer's mirror stays the supervisor's"
    );

    assert!(crate::gitrun::run_as_bot(&mark, &env, Some(&base), 10)
        .await
        .unwrap()
        .ok());
    let task = tmp.0.join("tasks/t1/acme__app");
    std::fs::create_dir_all(task.parent().unwrap()).unwrap();
    crate::isolation::chown(&tmp.0.join("tasks"));
    crate::isolation::chown(task.parent().unwrap());
    let add = crate::gitrun::git_as_bot(
        &base,
        &env,
        &[
            "worktree",
            "add",
            "--quiet",
            "-b",
            "tico/t1",
            &task.display().to_string(),
            "origin/main",
        ],
        30,
    )
    .await
    .unwrap();
    assert!(add.ok(), "{}", add.stderr);
    assert!(
        task.join("later.md").is_file(),
        "the refresh fetched the newer commit"
    );
    std::fs::write(task.join("work.txt"), "bot work\n").unwrap();
    crate::isolation::chown(&task.join("work.txt"));
    for args in [&["add", "work.txt"][..], &["commit", "-qm", "bot work"][..]] {
        let done = crate::gitrun::git_as_bot(&task, &env, args, 30)
            .await
            .unwrap();
        assert!(done.ok(), "{args:?}: {}", done.stderr);
    }
}

// A session left with mixed owners: the base index root's (644), a worktree's FETCH_HEAD and admin folder
// ticorun's (644, 755). The next turn's ensure and finish work as the bot and keep every mode.
#[cfg(target_os = "linux")]
#[tokio::test]
#[ignore = "requires a disposable Linux two-user environment"]
async fn isolated_mixed_owner_session_metadata_is_ensured_and_finished_as_the_bot() {
    assert_eq!(unsafe { libc::geteuid() }, 0);
    assert_eq!(crate::isolation::identity(), Some((10003, 10002)));
    let tmp = Tmp::new();
    let (bare, _) = remote(&tmp.0, "bot-ops");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "--no-hardlinks",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let session = sessions::path_for(&projects, "ops", "mixed");
    std::fs::create_dir_all(session.parent().unwrap()).unwrap();
    sh(
        &main,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico-session/mixed",
            session.to_str().unwrap(),
            "origin/main",
        ],
    );
    sh(&session, &["branch", "--set-upstream-to=origin/main"]);
    sh(&session, &["fetch", "-q"]);
    crate::isolation::adopt(&[bare.clone()]); // stands in for GitHub; local upload-pack runs as its owner
    let index = main.join(".git/index");
    let index_bytes = seed_owner(&index, 0, 0o644);
    let admin = main.join(".git/worktrees/mixed");
    let fetch_head = admin.join("FETCH_HEAD");
    seed_owner(&fetch_head, 10002, 0o644);
    seed_owner(&admin, 10002, 0o755);
    let env = turn_env(&tmp.0, &[]);

    assert_eq!(
        sessions::ensure(&main, &session, "mixed", &env)
            .await
            .unwrap(),
        ("origin/main".into(), "".into())
    );
    assert_eq!(owner_mode(&index), (10003, 0o644));
    assert_eq!(std::fs::read(&index).unwrap(), index_bytes);
    assert_eq!(owner_mode(&fetch_head), (10003, 0o644));
    assert_eq!(owner_mode(&admin), (10003, 0o755));
    let write = crate::gitrun::run_as_bot(
        &[
            "/bin/sh".into(),
            "-c".into(),
            "mkdir memory && printf lesson > memory/lesson.md".into(),
        ],
        &env,
        Some(&session),
        10,
    )
    .await
    .unwrap();
    assert!(write.ok(), "{}", write.stderr);
    assert_eq!(sessions::finish(&session, "run", &env, &[], true).await, "");
    assert_eq!(owner_mode(&admin), (10003, 0o755));
    assert_eq!(owner_mode(&fetch_head).0, 10003);
    assert_eq!(owner_mode(&index), (10003, 0o644));
}

#[tokio::test]
async fn a_task_lane_commits_its_memory_stamps_its_run_and_lands_beside_the_other_lanes() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-ops");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let session = sessions::path_for(&projects, "ops", "t1");

    let (tracked, problem) = sessions::ensure(&main, &session, "t1", &env).await.unwrap();
    assert_eq!((tracked.as_str(), problem.as_str()), ("origin/main", ""));
    assert_eq!(
        sh(&session, &["symbolic-ref", "--short", "HEAD"]),
        "tico-session/t1"
    );
    // A second turn on the task reuses the worktree.
    assert_eq!(
        sessions::ensure(&main, &session, "t1", &env)
            .await
            .unwrap()
            .1,
        ""
    );

    // The bot commits code and leaves a lesson uncommitted; another lane pushes meanwhile.
    std::fs::write(session.join("code.txt"), "work\n").unwrap();
    sh(&session, &["add", "code.txt"]);
    sh(&session, &["commit", "-qm", "Task work"]);
    std::fs::create_dir_all(session.join("memory")).unwrap();
    std::fs::write(session.join("memory/lesson.md"), "keep tests fast\n").unwrap();
    commit_and_push(&seed, "other.md", "another lane\n");

    assert_eq!(
        sessions::finish(&session, "run-1", &env, &[], true).await,
        ""
    );
    let log = sh(&session, &["log", "--format=%B%x00", "origin/main..HEAD"]);
    let bodies: Vec<&str> = log
        .split('\0')
        .map(str::trim)
        .filter(|b| !b.is_empty())
        .collect();
    assert_eq!(bodies.len(), 2, "{log}");
    assert!(
        bodies.iter().all(|b| b.ends_with("Tico-Run: run-1")),
        "{log}"
    );
    assert!(bodies
        .iter()
        .any(|b| b.starts_with("Memory from run run-1")));
    assert!(
        session.join("other.md").is_file(),
        "rebased onto what the other lane pushed"
    );

    // The push races one more lane: refused as behind, caught up, pushed.
    commit_and_push(&seed, "third.md", "a third lane\n");
    let (ahead, error) = execute::push_repo(&session, &env).await;
    assert_eq!((ahead, error.as_str()), (2, "non-fast-forward"));
    assert_eq!(sessions::catch_up(&session, &env).await, "");
    assert_eq!(execute::push_repo(&session, &env).await.1, "");
    let pushed = sh(
        &tmp.0,
        &[
            "--git-dir",
            bare.to_str().unwrap(),
            "log",
            "--format=%B",
            "main",
        ],
    );
    assert_eq!(pushed.matches("Tico-Run: run-1").count(), 2, "{pushed}");

    // Finished and fully pushed: the worktree and its branch go.
    assert!(sessions::remove(&main, &session, "t1", &env).await);
    assert!(!session.exists());
    assert_eq!(sh(&main, &["branch", "--list", "tico-session/t1"]), "");
}

pub(crate) fn bot_checkout(tmp: &Path) -> (PathBuf, PathBuf) {
    let (bare, _) = remote(tmp, "bot-ops");
    let projects = tmp.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    (projects, main)
}

#[tokio::test]
async fn the_session_worktree_cap_evicts_the_oldest_idle_checkout_and_restores_its_work() {
    let tmp = Tmp::new();
    let (projects, main) = bot_checkout(&tmp.0);
    std::fs::write(main.join(".git/info/exclude"), "notes/\ntarget/\n").unwrap();
    std::fs::write(main.join("user-draft"), "user stash").unwrap();
    sh(
        &main,
        &[
            "stash",
            "push",
            "--include-untracked",
            "-m",
            "existing user stash",
        ],
    );
    let user_stash = sh(&main, &["stash", "list", "--format=%H"]);
    let env = turn_env(&tmp.0, &[]);
    let path = |task: &str| sessions::path_for(&projects, "ops", task);
    for n in 0..sessions::SESSION_CAP {
        let task = format!("t{n:02}");
        let session = path(&task);
        assert_eq!(
            sessions::ensure(&main, &session, &task, &env)
                .await
                .unwrap()
                .1,
            ""
        );
        let modified = std::time::UNIX_EPOCH + std::time::Duration::from_secs(1000 + n as u64);
        std::fs::File::open(&session)
            .unwrap()
            .set_modified(modified)
            .unwrap();
    }
    let dirty = path("t01");
    std::fs::write(dirty.join("draft.md"), "staged content").unwrap();
    sh(&dirty, &["add", "draft.md"]);
    std::fs::write(dirty.join("draft.md"), "unstaged content").unwrap();
    std::fs::write(dirty.join("untracked.md"), "untracked content").unwrap();
    for (name, bytes) in [
        ("notes/local.md", "ignored draft"),
        ("target/blob", "build output"),
    ] {
        let file = dirty.join(name);
        std::fs::create_dir(file.parent().unwrap()).unwrap();
        std::fs::write(file, bytes).unwrap();
    }
    std::fs::File::open(&dirty)
        .unwrap()
        .set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(1001))
        .unwrap();

    let config_file = tmp.0.join("runner.json");
    std::fs::write(
        &config_file,
        json!({"projects_dir": projects, "repos": {"ops": main}}).to_string(),
    )
    .unwrap();
    let runner = crate::runner::Runner::new(
        crate::config::Config::load(&config_file).unwrap(),
        crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap(),
        crate::state::State::open(&tmp.0.join("state")).unwrap(),
    );
    for n in 0..sessions::SESSION_CAP {
        let task = format!("t{n:02}");
        let turn = json!({"bot": "ops", "lane": format!("task:{task}"), "task": {"id": task}});
        runner
            .lanes
            .attempts
            .lock()
            .unwrap()
            .insert(task, sessions::LiveTurn::of(&turn));
    }
    let lost = std::sync::atomic::AtomicBool::new(false);
    let mut attempt = json!({"id": "cap-test", "bot": "ops", "lane": "task:extra", "config": {}});
    let mut place = runner.enter_lanes(&attempt, &lost).await.unwrap();
    let extra = path("extra");
    let (_, problem) = runner
        .task_worktree(&place, &extra, &mut attempt, &env, &lost, None)
        .await
        .unwrap();
    assert!(problem.contains("no idle session worktree"), "{problem}");
    assert!(!extra.exists());

    // t00 remains active; t01 is the oldest idle checkout.
    runner
        .lanes
        .attempts
        .lock()
        .unwrap()
        .retain(|task, _| task == "t00");
    assert_eq!(
        runner
            .place_turn(&mut place, &mut attempt, &env, &lost)
            .await
            .unwrap(),
        ":worktree"
    );
    assert_eq!(place.session_path.as_ref(), Some(&extra));
    assert!(path("t00").exists() && path("t02").exists());
    assert!(!dirty.exists());

    let saved = "refs/tico/session-wip/t01";
    let extra_files = sh(
        &main,
        &["ls-tree", "-r", "--name-only", &format!("{saved}^3")],
    );
    assert!(extra_files.lines().any(|name| name == "notes/local.md"));
    assert!(!extra_files.lines().any(|name| name.starts_with("target/")));

    // Make room, then reopen. The stash restores both sides of the index and untracked files.
    sh(&main, &["worktree", "remove", extra.to_str().unwrap()]);
    assert_eq!(
        sessions::ensure(&main, &dirty, "t01", &env)
            .await
            .unwrap()
            .1,
        ""
    );
    assert_eq!(sh(&dirty, &["show", ":draft.md"]), "staged content");
    assert_eq!(
        std::fs::read_to_string(dirty.join("draft.md")).unwrap(),
        "unstaged content"
    );
    assert_eq!(
        std::fs::read_to_string(dirty.join("untracked.md")).unwrap(),
        "untracked content"
    );
    assert_eq!(
        std::fs::read_to_string(dirty.join("notes/local.md")).unwrap(),
        "ignored draft"
    );
    assert!(!dirty.join("target").exists());
    assert_eq!(sh(&main, &["stash", "list", "--format=%H"]), user_stash);
    assert_eq!(
        sh(
            &main,
            &[
                "for-each-ref",
                "--format=%(refname)",
                "refs/tico/session-wip",
                "refs/tico/session-recovery"
            ]
        ),
        ""
    );
}

#[tokio::test]
async fn a_moved_agents_idle_worktrees_go_and_come_back_with_their_work() {
    let tmp = Tmp::new();
    let (projects, main) = bot_checkout(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    let path = |task: &str| sessions::path_for(&projects, "ops", task);
    let old = std::time::UNIX_EPOCH + std::time::Duration::from_secs(1000);
    let age = |task: &str| {
        let admin = main.join(".git/worktrees").join(task);
        for p in [path(task), admin.join("index"), admin.join("logs/HEAD")] {
            std::fs::File::open(p).unwrap().set_modified(old).unwrap();
        }
    };
    for task in ["idle", "open", "fresh"] {
        let made = sessions::ensure(&main, &path(task), task, &env).await;
        assert_eq!(made.unwrap().1, "");
    }
    std::fs::write(path("idle").join("draft.md"), "unsaved").unwrap();
    sh(
        &path("idle"),
        &["commit", "-q", "--allow-empty", "-m", "unpushed"],
    );
    let commit = sh(&path("idle"), &["rev-parse", "HEAD"]);
    age("idle");
    age("open");

    let config_file = tmp.0.join("runner.json");
    std::fs::write(&config_file, json!({"projects_dir": projects}).to_string()).unwrap();
    let runner = crate::runner::Runner::new(
        crate::config::Config::load(&config_file).unwrap(),
        crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap(),
        crate::state::State::open(&tmp.0.join("state")).unwrap(),
    );
    let assign = |bots: Vec<Value>| {
        *runner.assignments.lock().unwrap() = std::sync::Arc::new(bots);
    };
    assign(vec![json!({"bot": "ops"})]);
    assert!(runner.moved_worktrees().is_empty(), "its agent lives here");
    assign(vec![
        json!({"bot": "ops-branch", "config": {"shared_from": "ops"}}),
    ]);
    let shared = runner.moved_worktrees().is_empty();
    assert!(shared, "an agent here still works in its repository");

    assign(vec![]);
    let log = path("open").join("server.log");
    let held: crate::disk_clean::Held =
        std::sync::Arc::new(move || Some(std::collections::HashSet::from([log.clone()])));
    let gone = runner
        .evict_moved(runner.moved_worktrees(), &held, &|| false)
        .await;
    assert_eq!(gone.gone.len(), 1);
    assert!(!path("idle").exists());
    assert!(
        path("open").exists(),
        "a process still has a file in it open"
    );
    assert!(path("fresh").exists(), "it changed today");

    let back = sessions::ensure(&main, &path("idle"), "idle", &env).await;
    assert_eq!(back.unwrap().1, "");
    assert_eq!(sh(&path("idle"), &["rev-parse", "HEAD"]), commit);
    assert_eq!(
        std::fs::read_to_string(path("idle").join("draft.md")).unwrap(),
        "unsaved"
    );
}

#[tokio::test]
async fn opening_or_closing_a_session_keeps_an_unowned_eviction_directory() {
    let tmp = Tmp::new();
    let (projects, main) = bot_checkout(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    let task = "unowned";
    let path = sessions::path_for(&projects, "ops", task);
    let unrelated = path.with_file_name(".evicted-unowned");
    std::fs::create_dir_all(&unrelated).unwrap();
    let draft = unrelated.join("draft");
    std::fs::write(&draft, "someone else's work").unwrap();

    let open = || sessions::ensure(&main, &path, task, &env);
    assert_eq!(open().await.unwrap().1, "");
    assert_eq!(open().await.unwrap().1, "");
    assert_eq!(
        std::fs::read_to_string(&draft).unwrap(),
        "someone else's work"
    );
    sh(&main, &["worktree", "remove", path.to_str().unwrap()]);
    assert!(sessions::remove(&main, &path, task, &env).await);
    assert_eq!(
        std::fs::read_to_string(&draft).unwrap(),
        "someone else's work"
    );
}

#[tokio::test]
async fn cleanup_keeps_a_replacement_at_the_recorded_parking_path() {
    let tmp = Tmp::new();
    let (projects, main) = bot_checkout(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    let task = "replacement";
    let path = sessions::path_for(&projects, "ops", task);
    let open = || sessions::ensure(&main, &path, task, &env);
    assert_eq!(open().await.unwrap().1, "");
    let parked = sessions::park_session(&main, &path).unwrap();
    let original = parked.with_extension("original");
    std::fs::rename(&parked, &original).unwrap();
    std::fs::create_dir(&parked).unwrap();
    let draft = parked.join("draft");
    std::fs::write(&draft, "someone else's work").unwrap();

    // The old record only applies to the actual moved checkout.
    assert!(sessions::remove(&main, &path, task, &env).await);
    assert_eq!(
        std::fs::read_to_string(&draft).unwrap(),
        "someone else's work"
    );
    assert!(original.join(".git").is_file());
}

#[tokio::test]
async fn an_interrupted_eviction_keeps_the_original_or_restores_from_its_durable_backup() {
    use std::os::unix::fs::PermissionsExt;

    let tmp = Tmp::new();
    let (projects, main) = bot_checkout(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    let task = "interrupted";
    let path = sessions::path_for(&projects, "ops", task);
    let open = || sessions::ensure(&main, &path, task, &env);
    assert_eq!(open().await.unwrap().1, "");
    let admin = PathBuf::from(sh(&path, &["rev-parse", "--absolute-git-dir"]));
    std::fs::write(path.join("draft"), "keep this").unwrap();
    std::fs::write(path.join("AGENT.md"), "edited tracked file").unwrap();
    let safe_env = crate::safegit::environment(&env);
    let backup = || sessions::save_session_wip(&path, &admin, task, &safe_env);
    assert_eq!(sh(&path, &["status", "--short"]).lines().count(), 2);

    // Interrupted after publishing the backup, before moving the original.
    backup().await.unwrap();
    assert_eq!(open().await.unwrap().1, "");
    assert_eq!(
        std::fs::read_to_string(path.join("draft")).unwrap(),
        "keep this"
    );
    assert_eq!(
        sh(
            &main,
            &[
                "for-each-ref",
                "--format=%(refname)",
                "refs/tico/session-wip"
            ]
        ),
        ""
    );

    // Interrupted after the move and after cleanup already removed a draft.
    backup().await.unwrap();
    let parked = sessions::park_session(&main, &path).unwrap();
    std::fs::remove_file(parked.join(".git")).unwrap();
    std::fs::remove_file(parked.join("draft")).unwrap();
    let locked = parked.join("build");
    std::fs::create_dir(&locked).unwrap();
    std::fs::write(locked.join("cached"), "discard this").unwrap();
    std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o555)).unwrap();

    assert_eq!(open().await.unwrap().1, "");
    assert_eq!(
        std::fs::read_to_string(path.join("draft")).unwrap(),
        "keep this"
    );
    assert_eq!(
        std::fs::read_to_string(path.join("AGENT.md")).unwrap(),
        "edited tracked file"
    );
    assert_eq!(sh(&main, &["stash", "list"]), "");
    if locked.exists() {
        std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    assert_eq!(open().await.unwrap().1, "");
    assert!(!parked.exists());
}

#[tokio::test]
async fn a_failed_session_restore_keeps_its_backup_without_replaying_it() {
    let tmp = Tmp::new();
    let (projects, main) = bot_checkout(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    let safe_env = crate::safegit::environment(&env);
    let task = "restore-conflict";
    let path = sessions::path_for(&projects, "ops", task);
    let open = || sessions::ensure(&main, &path, task, &env);
    assert_eq!(open().await.unwrap().1, "");
    std::fs::write(main.join(".git/info/exclude"), "draft\n").unwrap();
    let admin = PathBuf::from(sh(&path, &["rev-parse", "--absolute-git-dir"]));
    std::fs::write(path.join("draft"), "saved draft").unwrap();
    sessions::save_session_wip(&path, &admin, task, &safe_env)
        .await
        .unwrap();
    sh(&main, &["worktree", "remove", path.to_str().unwrap()]);
    sh(
        &main,
        &[
            "worktree",
            "add",
            path.to_str().unwrap(),
            "tico-session/restore-conflict",
        ],
    );
    std::fs::write(path.join("draft"), "new draft").unwrap();

    assert_eq!(open().await.unwrap().1, "");
    assert_eq!(
        std::fs::read_to_string(path.join("draft")).unwrap(),
        "new draft"
    );
    let recovery = "refs/tico/session-recovery/restore-conflict";
    assert_eq!(
        sh(&main, &["show", &format!("{recovery}^3:draft")]),
        "saved draft"
    );

    std::fs::remove_file(path.join("draft")).unwrap();
    assert_eq!(open().await.unwrap().1, "");
    assert!(!path.join("draft").exists());
    assert_eq!(
        sh(&main, &["for-each-ref", "--format=%(refname)", recovery]),
        recovery
    );
}

#[tokio::test]
async fn empty_folders_a_stopped_runner_left_do_not_count_toward_the_session_worktree_cap() {
    let tmp = Tmp::new();
    let (projects, main) = bot_checkout(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    // The runner makes a task's folder before git adds the worktree (checkout_groups::prepare); a runner stopped in
    // between leaves it empty.
    for n in 0..sessions::SESSION_CAP {
        std::fs::create_dir_all(sessions::path_for(&projects, "ops", &format!("left{n}"))).unwrap();
    }
    let task = sessions::path_for(&projects, "ops", "real");
    assert_eq!(
        sessions::ensure(&main, &task, "real", &env).await.unwrap(),
        ("origin/main".into(), "".into())
    );
}

#[tokio::test]
async fn no_session_worktree_is_made_under_5_gb_free_but_one_already_made_is_used() {
    let tmp = Tmp::new();
    let (projects, main) = bot_checkout(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    let kept = sessions::path_for(&projects, "ops", "kept");
    assert_eq!(
        sessions::ensure(&main, &kept, "kept", &env)
            .await
            .unwrap()
            .1,
        ""
    );

    sessions::FREE_BYTES.with(|v| v.set(Some(4 * 1024 * 1024 * 1024)));
    let new = sessions::path_for(&projects, "ops", "new");
    let (tracked, problem) = sessions::ensure(&main, &new, "new", &env).await.unwrap();
    assert_eq!(tracked, "");
    assert!(problem.contains("4.0 GB free"), "{problem}");
    assert!(problem.contains("needs 5 GB"), "{problem}");
    assert!(!new.exists());
    assert_eq!(sh(&main, &["branch", "--list", "tico-session/new"]), "");
    assert_eq!(
        sessions::ensure(&main, &kept, "kept", &env).await.unwrap(),
        ("origin/main".into(), "".into())
    );

    sessions::FREE_BYTES.with(|v| v.set(Some(5 * 1024 * 1024 * 1024)));
    assert_eq!(
        sessions::ensure(&main, &new, "new", &env).await.unwrap(),
        ("origin/main".into(), "".into())
    );
    sessions::FREE_BYTES.with(|v| v.set(None));
}

#[tokio::test]
async fn a_low_disk_takes_idle_worktrees_and_keeps_what_is_unsaved_in_them() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-qa");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-qa");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    std::fs::write(main.join(".gitignore"), "node_modules/\nnotes/\n").unwrap();
    sh(&main, &["add", ".gitignore"]);
    sh(&main, &["commit", "-qm", "ignore"]);
    sh(&main, &["push", "-q", "origin", "HEAD:main"]);
    let env = turn_env(&tmp.0, &[]);
    let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
    let lanes = sessions::Lanes::new(std::sync::Arc::new(crate::repositories::Repositories::new(
        &tmp.0, &tmp.0, client,
    )));
    let state = crate::state::State::open(&tmp.0.join("state")).unwrap();
    let make = |task: &str| sessions::path_for(&projects, "qa", task);
    let tasks = [
        "clean",
        "built",
        "changed",
        "ahead",
        "draft",
        "detached",
        "done",
        "done-changed",
        "hidden",
        "done-hidden",
        "running",
    ];
    for task in tasks {
        assert_eq!(
            sessions::ensure(&main, &make(task), task, &env)
                .await
                .unwrap()
                .1,
            ""
        );
    }
    // Build output is never kept.
    std::fs::create_dir_all(make("built").join("node_modules/pkg")).unwrap();
    std::fs::write(make("built").join("node_modules/pkg/index.js"), "x").unwrap();
    // A change, a commit no remote has, or a file a turn kept out of Git comes back with the task's next turn.
    for task in ["changed", "done-changed"] {
        std::fs::write(make(task).join("AGENT.md"), "# edited\n").unwrap();
    }
    // An edit Git is told not to show is in no snapshot: it stays.
    for (task, mark) in [
        ("hidden", "--skip-worktree"),
        ("done-hidden", "--assume-unchanged"),
    ] {
        sh(&make(task), &["update-index", mark, "AGENT.md"]);
        std::fs::write(make(task).join("AGENT.md"), "# local\n").unwrap();
    }
    std::fs::write(make("ahead").join("work.md"), "w\n").unwrap();
    sh(&make("ahead"), &["add", "work.md"]);
    sh(&make("ahead"), &["commit", "-qm", "unpushed"]);
    std::fs::create_dir_all(make("draft").join("notes")).unwrap();
    std::fs::write(make("draft").join("notes/plan.md"), "half done\n").unwrap();
    let ahead = sh(&make("ahead"), &["rev-parse", "HEAD"]);
    // HEAD is not on the task's branch, where the next turn would start: it stays.
    std::fs::write(make("detached").join("work.md"), "w\n").unwrap();
    sh(&make("detached"), &["add", "work.md"]);
    sh(
        &make("detached"),
        &["commit", "-qm", "unpushed on the branch"],
    );
    sh(
        &make("detached"),
        &["checkout", "-q", "--detach", "origin/main"],
    );
    for (task, goes) in [
        ("clean", true),
        ("built", true),
        ("changed", true),
        ("ahead", true),
        ("draft", true),
        ("detached", false),
        ("done", true),
        ("done-changed", true),
        ("hidden", false),
        ("done-hidden", false),
    ] {
        let done = task.starts_with("done");
        let path = make(task);
        let freed = sessions::evict_one(
            &lanes, &state, &main, &path, "qa", task, done, &projects, &env,
        );
        assert_eq!(freed.await.is_some(), goes, "{task}");
        assert_eq!(make(task).exists(), !goes, "{task}");
        let branch = sh(
            &main,
            &["branch", "--list", &format!("tico-session/{task}")],
        );
        // Only a finished task with nothing unsaved leaves no branch behind.
        assert_eq!(branch.is_empty(), task == "done", "{task}");
    }
    let saved = sh(
        &main,
        &["show", "refs/tico/session-wip/done-changed:AGENT.md"],
    );
    assert_eq!(saved, "# edited");
    // The next turn on the task makes it again, with its work.
    for (task, file, text) in [
        ("clean", "AGENT.md", None),
        ("changed", "AGENT.md", Some("# edited\n")),
        ("ahead", "work.md", Some("w\n")),
        ("draft", "notes/plan.md", Some("half done\n")),
    ] {
        let made = sessions::ensure(&main, &make(task), task, &env).await;
        assert_eq!(made.unwrap().1, "", "{task}");
        let found = std::fs::read_to_string(make(task).join(file)).unwrap();
        assert!(text.is_none_or(|text| text == found), "{task}: {found}");
    }
    assert_eq!(sh(&make("ahead"), &["rev-parse", "HEAD"]), ahead);

    // A command a turn left running in it may still write: it stays until that ends.
    #[cfg(target_os = "linux")]
    {
        let path = make("running");
        let mut command = std::process::Command::new("sleep")
            .arg("60")
            .current_dir(&path)
            .spawn()
            .unwrap();
        let evict = || {
            sessions::evict_one(
                &lanes, &state, &main, &path, "qa", "running", false, &projects, &env,
            )
        };
        let held = evict().await;
        command.kill().unwrap();
        command.wait().unwrap();
        assert_eq!(held, None);
        assert!(evict().await.is_some());
    }
}

#[tokio::test]
async fn an_idle_worktree_stays_when_a_turn_claims_its_task_while_git_is_busy() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-qa");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-qa");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let (raced, idle) = (
        sessions::path_for(&projects, "qa", "raced"),
        sessions::path_for(&projects, "qa", "idle"),
    );
    for (path, task) in [(&raced, "raced"), (&idle, "idle")] {
        assert_eq!(
            sessions::ensure(&main, path, task, &env).await.unwrap().1,
            ""
        );
    }
    let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
    let lanes = sessions::Lanes::new(std::sync::Arc::new(crate::repositories::Repositories::new(
        &tmp.0, &tmp.0, client,
    )));
    let state = crate::state::State::open(&tmp.0.join("state")).unwrap();
    // Another Git step holds the checkout; the removal waits for it with its first checks passed.
    let busy = lanes.git_lock(&main).lock_owned().await;
    let removal = sessions::evict_one(
        &lanes, &state, &main, &raced, "qa", "raced", false, &projects, &env,
    );
    tokio::pin!(removal);
    tokio::select! {
        biased;
        _ = &mut removal => panic!("the removal did not wait for the git lock"),
        _ = std::future::ready(()) => {}
    }
    // Meanwhile a main-lane turn of the bot claims the task: the worktree stays.
    lanes.attempts.lock().unwrap().insert(
        "a1".into(),
        sessions::LiveTurn::of(&json!({"bot": "qa", "lane": "main", "task": {"id": "raced"}})),
    );
    drop(busy);
    assert_eq!(removal.await, None);
    assert!(raced.join("AGENT.md").is_file());
    // With no turn on it, an idle one goes and its size is counted.
    let freed = sessions::evict_one(
        &lanes, &state, &main, &idle, "qa", "idle", false, &projects, &env,
    )
    .await;
    assert!(freed.is_some_and(|b| b > 0), "{freed:?}");
    assert!(!idle.exists());
}

#[tokio::test]
async fn an_existing_task_worktree_survives_a_base_checkout_without_an_upstream() {
    let tmp = Tmp::new();
    let (bare, _) = remote(&tmp.0, "bot-ops");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let session = sessions::path_for(&projects, "ops", "restart");

    assert_eq!(
        sessions::ensure(&main, &session, "restart", &env)
            .await
            .unwrap(),
        ("origin/main".into(), "".into())
    );

    // Simulate a restart where the base checkout's current branch no longer tracks GitHub. The existing task lane
    // still has its own origin/main tracking branch and must keep running in that worktree.
    sh(&main, &["checkout", "--quiet", "-b", "local-only"]);
    assert!(
        sessions::upstream(&main, &crate::safegit::environment(&env))
            .await
            .unwrap()
            .is_empty()
    );
    assert_eq!(
        sessions::ensure(&main, &session, "restart", &env)
            .await
            .unwrap(),
        ("origin/main".into(), "".into())
    );
    assert_eq!(
        sh(&session, &["symbolic-ref", "--short", "HEAD"]),
        "tico-session/restart"
    );
}

#[tokio::test]
async fn a_stateless_task_lane_commits_no_memory_and_leaves_what_it_wrote_in_memory_as_it_is() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-counsel");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-counsel");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let session = sessions::path_for(&projects, "rules-owner", "t2");
    assert_eq!(
        sessions::ensure(&main, &session, "t2", &env).await.unwrap(),
        ("origin/main".into(), "".into())
    );

    std::fs::write(session.join("code.txt"), "work\n").unwrap();
    sh(&session, &["add", "code.txt"]);
    sh(&session, &["commit", "-qm", "Task work"]);
    std::fs::create_dir_all(session.join("memory")).unwrap();
    std::fs::write(
        session.join("memory/lesson.md"),
        "an earlier document's terms\n",
    )
    .unwrap();

    assert_eq!(
        sessions::finish(&session, "run-2", &env, &[], false).await,
        ""
    );
    let log = sh(&session, &["log", "--format=%B", "origin/main..HEAD"]);
    assert!(!log.contains("Memory from run"), "{log}");
    assert!(
        sh(&session, &["status", "--porcelain"]).contains("memory/"),
        "what the bot wrote there stays uncommitted"
    );
}

#[tokio::test]
async fn a_memory_commit_takes_only_the_memory_folders_and_leaves_other_staged_changes_staged() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-memory");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-memory");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);

    // The bot staged the deletion of its own AGENT.md, then wrote a lesson under memory/.
    sh(&main, &["rm", "-q", "AGENT.md"]);
    std::fs::create_dir_all(main.join("memory")).unwrap();
    std::fs::write(main.join("memory/lesson.md"), "keep tests fast\n").unwrap();

    assert_eq!(sessions::finish(&main, "run-3", &env, &[], true).await, "");
    let memory_commit = sh(&main, &["show", "--name-only", "--format=%B", "HEAD"]);
    assert!(
        memory_commit.starts_with("Memory from run run-3"),
        "{memory_commit}"
    );
    assert!(
        memory_commit.contains("memory/lesson.md"),
        "{memory_commit}"
    );
    assert!(!memory_commit.contains("AGENT.md"), "{memory_commit}");
    assert_eq!(
        sh(&main, &["ls-tree", "--name-only", "HEAD", "AGENT.md"]),
        "AGENT.md",
        "the memory commit must not delete AGENT.md"
    );
    assert_eq!(
        sh(&main, &["diff", "--cached", "--name-only"]),
        "AGENT.md",
        "the deletion stays staged for the bot's own commit"
    );
}

#[tokio::test]
async fn a_memory_pass_keeps_a_file_staged_in_one_version_and_edited_in_another() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-versions");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-versions");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    std::fs::write(main.join("code.txt"), "base\n").unwrap();
    sh(&main, &["add", "code.txt"]);
    sh(&main, &["commit", "-qm", "code"]);
    sh(&main, &["push", "-q", "origin", "HEAD:main"]);

    // Version A is staged; the working tree then moves on to version B.
    std::fs::write(main.join("code.txt"), "version A\n").unwrap();
    sh(&main, &["add", "code.txt"]);
    std::fs::write(main.join("code.txt"), "version B\n").unwrap();
    std::fs::create_dir_all(main.join("memory")).unwrap();
    std::fs::write(main.join("memory/lesson.md"), "keep tests fast\n").unwrap();

    assert_eq!(sessions::finish(&main, "run-4", &env, &[], true).await, "");
    assert_eq!(
        sh(&main, &["show", ":code.txt"]),
        "version A",
        "the staged snapshot survives"
    );
    assert_eq!(
        std::fs::read_to_string(main.join("code.txt")).unwrap(),
        "version B\n",
        "the working tree survives"
    );
    assert_eq!(
        sh(&main, &["show", "--name-only", "--format=", "HEAD"]),
        "memory/lesson.md",
        "the memory commit takes only memory/"
    );
}

#[tokio::test]
async fn a_dirty_checkout_still_catches_up_pushes_its_memory_commit_and_keeps_its_edit() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-dirty");
    commit_and_push(&seed, "notes.txt", "base\n");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-dirty");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);

    // An unrelated tracked edit stays in the tree while the memory commit is made.
    std::fs::write(main.join("notes.txt"), "unrelated edit\n").unwrap();
    std::fs::create_dir_all(main.join("memory")).unwrap();
    std::fs::write(main.join("memory/lesson.md"), "keep tests fast\n").unwrap();
    assert_eq!(sessions::finish(&main, "run-5", &env, &[], true).await, "");

    // Another lane pushes meanwhile: the push is refused as behind, and the catch-up must still land.
    commit_and_push(&seed, "other.md", "another lane\n");
    let (ahead, error) = execute::push_repo(&main, &env).await;
    assert_eq!((ahead, error.as_str()), (1, "non-fast-forward"));
    assert_eq!(sessions::catch_up(&main, &env).await, "");
    assert_eq!(execute::push_repo(&main, &env).await.1, "");

    let pushed = sh(
        &tmp.0,
        &[
            "--git-dir",
            bare.to_str().unwrap(),
            "log",
            "--format=%B",
            "main",
        ],
    );
    assert!(pushed.contains("Memory from run run-5"), "{pushed}");
    assert_eq!(
        std::fs::read_to_string(main.join("notes.txt")).unwrap(),
        "unrelated edit\n",
        "the edit survives the catch-up"
    );
    assert!(main.join("other.md").is_file());
}

#[tokio::test]
async fn a_dirty_catch_up_never_overwrites_an_ignored_local_file_the_upstream_now_tracks() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-catchup-ignored");
    commit_and_push(&seed, "notes.txt", "base\n");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-catchup-ignored");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);

    // The bot ignores ignored.txt and holds work in it, and an unrelated tracked edit stays in the tree.
    std::fs::write(main.join(".git/info/exclude"), "ignored.txt\n").unwrap();
    std::fs::write(main.join("ignored.txt"), "local work\n").unwrap();
    std::fs::write(main.join("notes.txt"), "unrelated edit\n").unwrap();
    // Another lane makes GitHub track ignored.txt.
    commit_and_push(&seed, "ignored.txt", "upstream\n");

    let reason = sessions::catch_up(&main, &env).await;
    assert!(!reason.is_empty(), "the catch-up refuses and reports");
    assert_eq!(
        std::fs::read_to_string(main.join("ignored.txt")).unwrap(),
        "local work\n",
        "the ignored local file is unchanged"
    );
    assert_eq!(
        std::fs::read_to_string(main.join("notes.txt")).unwrap(),
        "unrelated edit\n"
    );
}

#[tokio::test]
async fn a_catch_up_held_by_staged_changes_names_them_and_merges_nothing() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-staged");
    commit_and_push(&seed, "code.txt", "base\n");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-staged");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);

    // A staged leftover outside the memory folders: the catch-up must not merge over it.
    std::fs::write(main.join("code.txt"), "staged\n").unwrap();
    sh(&main, &["add", "code.txt"]);
    commit_and_push(&seed, "other.md", "another lane\n");

    let reason = sessions::catch_up(&main, &env).await;
    assert!(
        reason.contains("staged") && reason.contains("code.txt"),
        "the refusal names the staged paths: {reason}"
    );
    assert!(!main.join("other.md").exists(), "nothing is merged");
    assert_eq!(sh(&main, &["diff", "--cached", "--name-only"]), "code.txt");
}

#[tokio::test]
async fn a_busy_checkout_skips_the_heal_without_fetching() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (path, _seed) = wiped_clone(&tmp.0, "bot-busyfetch", &env).await;
    let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
    let lanes = crate::sessions::Lanes::new(std::sync::Arc::new(
        crate::repositories::Repositories::new(&tmp.0, &tmp.0, client),
    ));
    let tip_before = sh(&path, &["rev-parse", "origin/main"]);

    let turn = lanes.checkout("bot-busyfetch").lock_owned().await;
    let problem = fetchrepo::heal_free_checkout(&lanes, "bot-busyfetch", &path, &env).await;
    drop(turn);
    assert!(!problem.is_empty(), "a busy checkout is skipped");
    assert_eq!(
        sh(&path, &["rev-parse", "origin/main"]),
        tip_before,
        "no fetch ran while the checkout was busy"
    );
}

#[tokio::test]
async fn a_memory_pass_checkout_drops_its_edits_and_commits_and_leaves_main_alone() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-pass");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-pass");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let session = sessions::path_for(&projects, "tico-pass", "t4");
    assert_eq!(
        sessions::ensure(&main, &session, "t4", &env).await.unwrap(),
        ("origin/main".into(), "".into())
    );
    let base = sh(&session, &["rev-parse", "HEAD"]);

    // A pass commits outside memory/ and edits memory/ without committing it; both must be gone after the turn.
    std::fs::write(session.join("stray.txt"), "outside memory\n").unwrap();
    sh(&session, &["add", "stray.txt"]);
    sh(&session, &["commit", "-qm", "Pass commit"]);
    std::fs::create_dir_all(session.join("memory")).unwrap();
    std::fs::write(
        session.join("memory/learnings.md"),
        "a rule the pass rewrote\n",
    )
    .unwrap();

    let changed = sessions::discard_pass(&session, &env).await.unwrap();
    assert!(
        changed.iter().any(|c| c.starts_with("commit ")),
        "{changed:?}"
    );
    assert!(
        changed.iter().any(|c| c.contains("memory/learnings.md")),
        "{changed:?}"
    );
    assert_eq!(
        sh(&session, &["rev-parse", "HEAD"]),
        base,
        "the pass's commit is dropped"
    );
    assert_eq!(
        sh(&session, &["status", "--porcelain"]),
        "",
        "nothing is left uncommitted"
    );
    assert!(!session.join("stray.txt").exists() && !session.join("memory").exists());
    assert_eq!(
        sh(&session, &["rev-parse", "origin/main"]),
        base,
        "nothing reached main"
    );
    assert_eq!(
        sh(&session, &["log", "--format=%H", "origin/main..HEAD"]),
        ""
    );
}

#[tokio::test]
async fn a_memory_pass_with_nothing_changed_discards_nothing_and_says_so() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-quiet");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-quiet");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let session = sessions::path_for(&projects, "tico-quiet", "t5");
    assert_eq!(
        sessions::ensure(&main, &session, "t5", &env).await.unwrap(),
        ("origin/main".into(), "".into())
    );
    assert_eq!(
        sessions::discard_pass(&session, &env).await.unwrap(),
        Vec::<String>::new()
    );
}

#[tokio::test]
async fn a_task_without_an_upstream_reports_that_before_a_leftover_path() {
    let tmp = Tmp::new();
    let projects = tmp.0.join("projects");
    let main = projects.join("bot-ops");
    std::fs::create_dir_all(&main).unwrap();
    sh(&main, &["init", "-q", "-b", "main"]);
    std::fs::write(main.join("AGENT.md"), "# Ops\n").unwrap();
    sh(&main, &["add", "-A"]);
    sh(&main, &["commit", "-qm", "start"]);
    let env = turn_env(&tmp.0, &[]);
    let task = sessions::path_for(&projects, "ops", "leftover");
    std::fs::create_dir_all(&task).unwrap();
    std::fs::write(task.join("keep"), "untouched").unwrap();

    assert_eq!(
        sessions::ensure(&main, &task, "leftover", &env)
            .await
            .unwrap(),
        (String::new(), sessions::NO_UPSTREAM.into())
    );
    assert_eq!(
        std::fs::read_to_string(task.join("keep")).unwrap(),
        "untouched"
    );
}

#[tokio::test]
async fn an_upstream_the_bot_set_but_never_fetched_is_no_upstream_not_an_unreadable_one() {
    // Acme, Nov 11: Reviewer 2's repository was made on its computer with no remote. With its GitHub repository out
    // of the App's reach, the bot added `origin` and set main to track `origin/main` itself; nothing was ever fetched.
    // Every task turn then waited two minutes for a worktree and was handed back, forever. Git confirms there is no
    // `origin/main` to share, so the turn runs in the checkout as it did before the bot set the upstream.
    let tmp = Tmp::new();
    let projects = tmp.0.join("projects");
    let main = projects.join("bot-reviewer-2");
    std::fs::create_dir_all(&main).unwrap();
    sh(&main, &["init", "-q", "-b", "main"]);
    std::fs::write(main.join("AGENT.md"), "# Reviewer\n").unwrap();
    sh(&main, &["add", "-A"]);
    sh(&main, &["commit", "-qm", "start"]);
    let unreachable = tmp.0.join("never-fetched.git");
    sh(
        &main,
        &["remote", "add", "origin", unreachable.to_str().unwrap()],
    );
    sh(&main, &["config", "branch.main.remote", "origin"]);
    sh(&main, &["config", "branch.main.merge", "refs/heads/main"]);
    let env = turn_env(&tmp.0, &[]);
    assert_eq!(
        sessions::upstream(&main, &crate::safegit::environment(&env))
            .await
            .unwrap(),
        ""
    );
    let task = sessions::path_for(&projects, "reviewer-2", "t1");
    assert_eq!(
        sessions::ensure(&main, &task, "t1", &env).await.unwrap(),
        (String::new(), sessions::NO_UPSTREAM.into())
    );
    assert!(!task.exists(), "no task worktree was made");

    // An upstream on a remote that is not configured at all is still unreadable, not proof of none.
    sh(&main, &["config", "branch.main.remote", "missing-remote"]);
    let error = match sessions::upstream(&main, &crate::safegit::environment(&env)).await {
        Err(crate::gitrun::Fault::Io(why)) => why,
        other => panic!("expected an unreadable upstream, got {other:?}"),
    };
    assert!(
        error.starts_with(sessions::UPSTREAM_LOOKUP_FAILED),
        "{error}"
    );
}

#[tokio::test]
async fn a_shared_checkout_never_forces_and_says_which_files_conflict() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-eng");
    let mine = tmp.0.join("mine");
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            mine.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    std::fs::write(mine.join("AGENT.md"), "# Mine\n").unwrap();
    sh(&mine, &["commit", "-qam", "my lesson"]);
    commit_and_push(&seed, "AGENT.md", "# Theirs\n");

    assert_eq!(execute::push_repo(&mine, &env).await.1, "non-fast-forward");
    let problem = sessions::catch_up(&mine, &env).await;
    assert!(
        problem.contains("they conflict with its unpushed commits in AGENT.md"),
        "{problem}"
    );
    assert!(
        !mine.join(".git/rebase-merge").exists() && !mine.join(".git/rebase-apply").exists(),
        "the rebase was undone"
    );
    assert_eq!(
        std::fs::read_to_string(mine.join("AGENT.md")).unwrap(),
        "# Mine\n"
    );

    // Before a turn a clean shared checkout rebases; one with leftovers says so and is left alone.
    sh(&mine, &["reset", "-q", "--hard", "origin/main"]);
    commit_and_push(&seed, "notes.md", "from another branch\n");
    assert_eq!(sessions::sync_shared(&mine, &env).await, "");
    assert!(mine.join("notes.md").is_file());
    std::fs::write(mine.join("notes.md"), "edited\n").unwrap();
    assert_eq!(
        sessions::sync_shared(&mine, &env).await,
        "it has uncommitted changes from an earlier turn"
    );
}

/// Product Owner on the Tico Team box: two of its checkouts each added a learning at the end of memory/learnings.md,
/// and the push after a turn stopped on the conflict for good. Both lines are kept and the push goes through; a
/// rewritten file (memory/state.md) still stops the catch-up and names it, with nothing half-done left behind.
#[tokio::test]
async fn memory_notes_both_checkouts_added_to_keep_both_sides_and_push() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-product-owner");
    std::fs::create_dir_all(seed.join("memory")).unwrap();
    std::fs::write(seed.join("memory/learnings.md"), "# Learnings\n\n- first\n").unwrap();
    std::fs::write(seed.join("memory/state.md"), "idle\n").unwrap();
    sh(&seed, &["add", "-A"]);
    sh(&seed, &["commit", "-qm", "memory"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    let mine = tmp.0.join("mine");
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            mine.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);

    std::fs::write(
        mine.join("memory/learnings.md"),
        "# Learnings\n\n- first\n- mine\n",
    )
    .unwrap();
    sh(&mine, &["commit", "-qam", "my learning"]);
    commit_and_push(
        &seed,
        "memory/learnings.md",
        "# Learnings\n\n- first\n- theirs\n",
    );

    assert_eq!(execute::push_repo(&mine, &env).await.1, "non-fast-forward");
    assert_eq!(sessions::catch_up(&mine, &env).await, "");
    assert_eq!(execute::push_repo(&mine, &env).await.1, "");
    let learnings = std::fs::read_to_string(mine.join("memory/learnings.md")).unwrap();
    assert!(
        learnings.contains("- mine\n")
            && learnings.contains("- theirs\n")
            && !learnings.contains("<<<<<<<"),
        "{learnings}"
    );
    // The bot's own git is untouched: nothing was written into the repository or its config.
    assert_eq!(sh(&mine, &["status", "--porcelain"]), "");
    assert!(!mine.join(".gitattributes").exists() && !mine.join(".git/info/attributes").exists());

    // A task lane's rebase after its turn keeps both sides the same way.
    std::fs::write(
        mine.join("memory/learnings.md"),
        format!("{learnings}- lane\n"),
    )
    .unwrap();
    sh(&mine, &["commit", "-qam", "lane learning"]);
    commit_and_push(
        &seed,
        "memory/learnings.md",
        &format!("{learnings}- other lane\n"),
    );
    assert_eq!(sessions::finish(&mine, "run-1", &env, &[], true).await, "");
    let learnings = std::fs::read_to_string(mine.join("memory/learnings.md")).unwrap();
    assert!(
        learnings.contains("- lane\n") && learnings.contains("- other lane\n"),
        "{learnings}"
    );
    assert_eq!(execute::push_repo(&mine, &env).await.1, "");

    // state.md is rewritten whole each turn: a clash there is a real conflict, undone and named.
    std::fs::write(mine.join("memory/state.md"), "working on A\n").unwrap();
    sh(&mine, &["commit", "-qam", "my state"]);
    commit_and_push(&seed, "memory/state.md", "working on B\n");
    assert_eq!(execute::push_repo(&mine, &env).await.1, "non-fast-forward");
    let problem = sessions::catch_up(&mine, &env).await;
    assert!(
        problem.contains("they conflict with its unpushed commits in memory/state.md"),
        "{problem}"
    );
    assert!(!mine.join(".git/rebase-merge").exists() && !mine.join(".git/rebase-apply").exists());
    assert_eq!(
        std::fs::read_to_string(mine.join("memory/state.md")).unwrap(),
        "working on A\n"
    );
}

/// Agent Ops, COO, Support and PR Reviewer on the Tico Team box: "Not possible to fast-forward" before each turn and a
/// refused push after it, only logged, for hours. The turn's prompt now tells the bot to fix its own checkout.
#[tokio::test]
async fn a_bots_own_diverged_checkout_is_named_in_its_prompt() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "emp-coo");
    let mine = tmp.0.join("mine");
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            mine.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    std::fs::write(mine.join("AGENT.md"), "# Mine\n").unwrap();
    sh(&mine, &["commit", "-qam", "my lesson"]);
    commit_and_push(&seed, "AGENT.md", "# Theirs\n");
    commit_and_push(&seed, "notes.md", "more\n");
    let before = sh(&mine, &["rev-parse", "HEAD"]);

    assert!(!execute::pull_repo(&mine, &env).await.is_empty());
    let problem = sessions::divergence(&mine, &env).await;
    assert_eq!(problem, "it has 1 commits `origin/main` doesn't, and `origin/main` has 2 it doesn't; conflicting files: AGENT.md");
    assert_eq!(sh(&mine, &["rev-parse", "HEAD"]), before, "nothing moved");
    let mut attempt = json!({"bot": "assistant", "config": {}, "repo_sync_problem": sessions::own_sync_line(&mine, &problem)});
    let mut lines = vec![(
        crate::prompt::Part::Standing,
        "You are assistant.".to_string(),
    )];
    sessions::prompt_head(&attempt, &mut lines);
    assert!(
        lines[0].1.starts_with(&format!(
            "Before anything else: your repository `{}` has diverged",
            mine.display()
        )),
        "{lines:?}"
    );
    assert!(lines[0].1.ends_with("keeping both sides' facts, and push."));
    assert_eq!(
        lines[0].0,
        crate::prompt::Part::Turn,
        "a sync problem is the turn's own, never left out as standing"
    );
    // A shared checkout says it its own way; an up-to-date one says nothing.
    attempt["config"] = json!({"shared": true});
    let mut lines = vec![];
    sessions::prompt_head(&attempt, &mut lines);
    assert!(!lines.iter().any(|(_, l)| l.contains("has diverged")));
    sh(&mine, &["reset", "-q", "--hard", "origin/main"]);
    assert_eq!(sessions::divergence(&mine, &env).await, "");
}

#[tokio::test]
async fn fetching_a_bots_repository_clones_it_and_leaves_no_half_clone() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-ops");
    let env = turn_env(&tmp.0, &[]);
    let url = bare.display().to_string();
    let path = tmp.0.join("projects/bot-ops");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    assert_eq!(
        fetchrepo::clone_repository(&path, "org/bot-ops", &env, Some(&url)).await,
        ("cloned", String::new())
    );
    assert!(path.join("AGENT.md").is_file());
    let beside = || std::fs::read_dir(path.parent().unwrap()).unwrap().count();
    assert_eq!(beside(), 1, "nothing is left beside it");
    let (state, detail) = fetchrepo::clone_repository(&path, "org/bot-ops", &env, Some(&url)).await;
    assert_eq!(
        (state, detail.as_str()),
        (
            "failed",
            "bot-ops already exists here and is not an empty folder; left as it is"
        )
    );

    // A download the runner's restart cut off is started again.
    std::fs::remove_dir_all(&path).unwrap();
    std::fs::create_dir_all(path.with_file_name(".bot-ops.part").join(".git")).unwrap();
    assert_eq!(
        fetchrepo::clone_repository(&path, "org/bot-ops", &env, Some(&url)).await,
        ("cloned", String::new())
    );
    assert_eq!(beside(), 1);

    // GitHub's repository is still empty: nothing is left behind to block the next try.
    let empty = tmp.0.join("empty.git");
    sh(&tmp.0, &["init", "--bare", "-q", empty.to_str().unwrap()]);
    let target = tmp.0.join("projects/bot-new");
    let (state, detail) = fetchrepo::clone_repository(
        &target,
        "org/bot-new",
        &env,
        Some(&empty.display().to_string()),
    )
    .await;
    assert_eq!(state, "failed");
    assert!(
        detail.starts_with("GitHub's org/bot-new is empty"),
        "{detail}"
    );
    assert!(!target.exists());
    let (state, _) = fetchrepo::clone_repository(
        &target,
        "org/bot-new",
        &env,
        Some(&tmp.0.join("missing.git").display().to_string()),
    )
    .await;
    assert_eq!(state, "failed");
    assert!(!target.exists());
}

#[tokio::test]
async fn a_checkout_that_lost_its_agent_file_fast_forwards_to_github_when_github_has_it_again() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-heal");
    let env = turn_env(&tmp.0, &[]);
    let path = tmp.0.join("projects/bot-heal");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    assert_eq!(
        fetchrepo::clone_repository(
            &path,
            "org/bot-heal",
            &env,
            Some(&bare.display().to_string())
        )
        .await,
        ("cloned", String::new())
    );

    // The bot's commit deletes AGENT.md and is pushed; then GitHub reverts it.
    sh(&path, &["rm", "-q", "AGENT.md"]);
    sh(&path, &["commit", "-qm", "Memory from run wipe"]);
    sh(&path, &["push", "-q", "origin", "HEAD:main"]);
    sh(&seed, &["pull", "-q"]);
    sh(&seed, &["revert", "--no-edit", "HEAD"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    assert!(!path.join("AGENT.md").exists());

    assert_eq!(fetchrepo::heal_checkout(&path, &env).await, "");
    assert!(path.join("AGENT.md").is_file());
    assert_eq!(
        sh(&path, &["rev-parse", "HEAD"]),
        sh(&path, &["rev-parse", "@{u}"]),
        "fast-forwarded to GitHub's tip"
    );
    assert_eq!(sh(&path, &["status", "--porcelain"]), "");
}

#[tokio::test]
async fn a_checkout_with_an_unpushed_commit_is_left_alone_and_still_reports_the_problem() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-local");
    let env = turn_env(&tmp.0, &[]);
    let path = tmp.0.join("projects/bot-local");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    assert_eq!(
        fetchrepo::clone_repository(
            &path,
            "org/bot-local",
            &env,
            Some(&bare.display().to_string())
        )
        .await,
        ("cloned", String::new())
    );

    // A local commit that deletes AGENT.md and is never pushed; GitHub still has the file.
    sh(&path, &["rm", "-q", "AGENT.md"]);
    sh(&path, &["commit", "-qm", "Local wipe"]);
    let head = sh(&path, &["rev-parse", "HEAD"]);

    let problem = fetchrepo::heal_checkout(&path, &env).await;
    assert!(
        !problem.is_empty(),
        "a checkout with local commits is not healed"
    );
    assert!(!path.join("AGENT.md").exists());
    assert_eq!(
        sh(&path, &["rev-parse", "HEAD"]),
        head,
        "no commit is dropped"
    );
    assert!(path.join(".git").is_dir(), "the folder stays");
}

fn test_lanes(root: &Path) -> crate::sessions::Lanes {
    let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
    crate::sessions::Lanes::new(std::sync::Arc::new(crate::repositories::Repositories::new(
        root, root, client,
    )))
}

/// The folders beside `path` whose names start with its own, other than `path` itself.
fn beside(path: &Path) -> Vec<PathBuf> {
    let name = path.file_name().unwrap().to_string_lossy().to_string();
    let mut out: Vec<PathBuf> = std::fs::read_dir(path.parent().unwrap())
        .unwrap()
        .flatten()
        .map(|e| e.path())
        .filter(|p| p != path && p.file_name().unwrap().to_string_lossy().contains(&name))
        .collect();
    out.sort();
    out
}

/// A checkout that cannot fast-forward (a local commit deleted AGENT.md and was never pushed) is cloned again from
/// GitHub; the old copy is kept beside it with its commit, so nothing is lost and the bot runs again.
#[tokio::test]
async fn a_checkout_that_cannot_fast_forward_is_cloned_again_and_the_old_copy_kept() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-reclone");
    let env = turn_env(&tmp.0, &[]);
    let path = tmp.0.join("projects/bot-reclone");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    let url = bare.display().to_string();
    assert_eq!(
        fetchrepo::clone_repository(&path, "org/bot-reclone", &env, Some(&url)).await,
        ("cloned", String::new())
    );
    sh(&path, &["rm", "-q", "AGENT.md"]);
    sh(&path, &["commit", "-qm", "Local wipe"]);
    std::fs::write(path.join("scratch.txt"), "untracked work\n").unwrap();
    let head = sh(&path, &["rev-parse", "HEAD"]);

    let lanes = test_lanes(&tmp.0);
    let problem = fetchrepo::heal_or_replace(
        &lanes,
        "bot-reclone",
        &path,
        &env,
        "org/bot-reclone",
        Some(&url),
    )
    .await;
    assert_eq!(problem, "");
    assert!(
        path.join("AGENT.md").is_file(),
        "the bot has its instructions again"
    );
    assert_eq!(
        sh(&path, &["rev-parse", "HEAD"]),
        sh(&path, &["rev-parse", "@{u}"])
    );
    let kept = beside(&path);
    assert_eq!(
        kept.len(),
        1,
        "only the set-aside copy is left beside it: {kept:?}"
    );
    assert!(kept[0]
        .file_name()
        .unwrap()
        .to_string_lossy()
        .contains(".set-aside-"));
    assert_eq!(
        sh(&kept[0], &["rev-parse", "HEAD"]),
        head,
        "the local commit is kept"
    );
    assert_eq!(
        std::fs::read_to_string(kept[0].join("scratch.txt")).unwrap(),
        "untracked work\n"
    );
}

/// When GitHub's own copy has no instructions file either, nothing is moved and no fresh clone is left behind.
#[tokio::test]
async fn a_checkout_is_not_replaced_when_githubs_copy_has_no_instructions_either() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-nofile");
    let env = turn_env(&tmp.0, &[]);
    let path = tmp.0.join("projects/bot-nofile");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    let url = bare.display().to_string();
    assert_eq!(
        fetchrepo::clone_repository(&path, "org/bot-nofile", &env, Some(&url)).await,
        ("cloned", String::new())
    );
    sh(&seed, &["rm", "-q", "AGENT.md"]);
    sh(&seed, &["commit", "-qm", "Wipe on GitHub"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    sh(&path, &["rm", "-q", "AGENT.md"]);
    sh(&path, &["commit", "-qm", "Local wipe"]);
    let head = sh(&path, &["rev-parse", "HEAD"]);

    let lanes = test_lanes(&tmp.0);
    let problem = fetchrepo::heal_or_replace(
        &lanes,
        "bot-nofile",
        &path,
        &env,
        "org/bot-nofile",
        Some(&url),
    )
    .await;
    assert!(problem.contains("no AGENTS.md either"), "{problem}");
    assert_eq!(
        sh(&path, &["rev-parse", "HEAD"]),
        head,
        "the checkout is left as it is"
    );
    assert!(
        beside(&path).is_empty(),
        "no clone or copy is left beside it"
    );
}

/// A checkout with a live task worktree is not replaced, even when it cannot fast-forward: a task turn reuses only
/// a worktree whose common Git folder is the bot's current checkout (sessions::ensure), so a replacement would cut
/// the task off from its branch and unpushed commit. A worktree whose folder is gone does not hold it back.
#[tokio::test]
async fn a_checkout_with_a_live_task_worktree_is_not_replaced() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-linked");
    let env = turn_env(&tmp.0, &[]);
    let path = tmp.0.join("projects/bot-linked");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    let url = bare.display().to_string();
    assert_eq!(
        fetchrepo::clone_repository(&path, "org/bot-linked", &env, Some(&url)).await,
        ("cloned", String::new())
    );
    let task = tmp.0.join("tasks/t1/bot-linked");
    std::fs::create_dir_all(task.parent().unwrap()).unwrap();
    let gone = tmp.0.join("tasks/t0/bot-linked");
    sh(
        &path,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico/t0",
            gone.to_str().unwrap(),
        ],
    );
    std::fs::remove_dir_all(&gone).unwrap();
    sh(
        &path,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico/t1",
            task.to_str().unwrap(),
        ],
    );
    std::fs::write(task.join("work.txt"), "task work\n").unwrap();
    sh(&task, &["add", "work.txt"]);
    sh(&task, &["commit", "-qm", "Unpushed task work"]);
    let work = sh(&task, &["rev-parse", "HEAD"]);
    sh(&path, &["rm", "-q", "AGENT.md"]);
    sh(&path, &["commit", "-qm", "Local wipe"]);
    let head = sh(&path, &["rev-parse", "HEAD"]);

    let lanes = test_lanes(&tmp.0);
    let problem = fetchrepo::heal_or_replace(
        &lanes,
        "bot-linked",
        &path,
        &env,
        "org/bot-linked",
        Some(&url),
    )
    .await;
    assert!(problem.contains(task.to_str().unwrap()), "{problem}");
    assert!(!problem.contains(gone.to_str().unwrap()), "{problem}");
    assert_eq!(
        sh(&path, &["rev-parse", "HEAD"]),
        head,
        "the checkout stays"
    );
    assert!(
        beside(&path).is_empty(),
        "no clone or copy is left beside it"
    );
    let common = sh(
        &task,
        &["rev-parse", "--path-format=absolute", "--git-common-dir"],
    );
    assert_eq!(
        std::path::Path::new(&common).canonicalize().unwrap(),
        path.join(".git").canonicalize().unwrap(),
        "the task worktree still belongs to the bot's checkout"
    );
    assert_eq!(
        sh(&path, &["rev-parse", "tico/t1"]),
        work,
        "the task's commit is reachable"
    );

    std::fs::remove_dir_all(&task).unwrap();
    let problem = fetchrepo::heal_or_replace(
        &lanes,
        "bot-linked",
        &path,
        &env,
        "org/bot-linked",
        Some(&url),
    )
    .await;
    assert_eq!(problem, "", "with no live worktree left it is replaced");
    assert!(path.join("AGENT.md").is_file());
}

/// A task worktree that git recorded with a relative gitdir (worktree.useRelativePaths) also keeps the checkout in
/// place: the path is read from the worktree's admin folder, not from the runner's working folder.
#[tokio::test]
async fn a_relative_task_worktree_also_keeps_the_checkout_in_place() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-rel");
    let env = turn_env(&tmp.0, &[]);
    let path = tmp.0.join("projects/bot-rel");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    let url = bare.display().to_string();
    assert_eq!(
        fetchrepo::clone_repository(&path, "org/bot-rel", &env, Some(&url)).await,
        ("cloned", String::new())
    );
    let task = tmp.0.join("tasks/t1/bot-rel");
    std::fs::create_dir_all(task.parent().unwrap()).unwrap();
    sh(
        &path,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico/t1",
            task.to_str().unwrap(),
        ],
    );
    let admin = path.join(".git/worktrees/bot-rel");
    // admin -> worktrees -> .git -> bot-rel -> projects -> the temp root
    std::fs::write(
        admin.join("gitdir"),
        "../../../../../tasks/t1/bot-rel/.git\n",
    )
    .unwrap();
    sh(&path, &["rm", "-q", "AGENT.md"]);
    sh(&path, &["commit", "-qm", "Local wipe"]);
    let head = sh(&path, &["rev-parse", "HEAD"]);

    let lanes = test_lanes(&tmp.0);
    let problem =
        fetchrepo::heal_or_replace(&lanes, "bot-rel", &path, &env, "org/bot-rel", Some(&url)).await;
    assert!(problem.contains("task worktrees"), "{problem}");
    assert_eq!(
        sh(&path, &["rev-parse", "HEAD"]),
        head,
        "the checkout stays"
    );
    assert!(
        beside(&path).is_empty(),
        "no clone or copy is left beside it"
    );
}

/// A clone whose own commit deleted AGENT.md and was pushed; then GitHub's copy is reverted from the seed.
async fn wiped_clone(root: &Path, name: &str, env: &Env) -> (PathBuf, PathBuf) {
    let (bare, seed) = remote(root, name);
    let path = root.join("projects").join(name);
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    assert_eq!(
        fetchrepo::clone_repository(
            &path,
            &format!("org/{name}"),
            env,
            Some(&bare.display().to_string())
        )
        .await,
        ("cloned", String::new())
    );
    sh(&path, &["rm", "-q", "AGENT.md"]);
    sh(&path, &["commit", "-qm", "Memory from run wipe"]);
    sh(&path, &["push", "-q", "origin", "HEAD:main"]);
    sh(&seed, &["pull", "-q"]);
    sh(&seed, &["revert", "--no-edit", "HEAD"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    assert!(!path.join("AGENT.md").exists());
    (path, seed)
}

#[tokio::test]
async fn healing_never_overwrites_an_ignored_local_file_that_github_now_tracks() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (path, seed) = wiped_clone(&tmp.0, "bot-ignored", &env).await;

    // GitHub now tracks notes.txt; this checkout ignores it and holds new work in it.
    std::fs::write(seed.join("notes.txt"), "upstream\n").unwrap();
    sh(&seed, &["add", "-A"]);
    sh(&seed, &["commit", "-qm", "notes"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    std::fs::write(path.join(".git/info/exclude"), "notes.txt\n").unwrap();
    std::fs::write(path.join("notes.txt"), "local work\n").unwrap();
    let head = sh(&path, &["rev-parse", "HEAD"]);

    let problem = fetchrepo::heal_checkout(&path, &env).await;
    assert!(!problem.is_empty(), "the heal refuses and reports");
    assert_eq!(
        std::fs::read_to_string(path.join("notes.txt")).unwrap(),
        "local work\n"
    );
    assert_eq!(sh(&path, &["rev-parse", "HEAD"]), head);
    assert!(!path.join("AGENT.md").exists());
}

#[tokio::test]
async fn a_checkout_held_by_a_turn_is_not_healed_until_the_turn_lets_go() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (path, _seed) = wiped_clone(&tmp.0, "bot-busy", &env).await;
    let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
    let lanes = crate::sessions::Lanes::new(std::sync::Arc::new(
        crate::repositories::Repositories::new(&tmp.0, &tmp.0, client),
    ));

    let turn = lanes.checkout("bot-busy").lock_owned().await;
    let problem = fetchrepo::heal_free_checkout(&lanes, "bot-busy", &path, &env).await;
    assert!(!problem.is_empty(), "a busy checkout is skipped");
    assert!(!path.join("AGENT.md").exists(), "and left as it is");
    drop(turn);

    assert_eq!(
        fetchrepo::heal_free_checkout(&lanes, "bot-busy", &path, &env).await,
        ""
    );
    assert!(path.join("AGENT.md").is_file());
}

#[tokio::test]
async fn a_missing_agent_file_inside_the_retry_window_answers_from_the_cache_without_git() {
    let tmp = Tmp::new();
    let projects = tmp.0.join("workspace");
    std::fs::create_dir_all(&projects).unwrap();
    let bot = format!("cache-{}", uuid::Uuid::new_v4().simple());
    let config_path = tmp.0.join("runner.json");
    std::fs::write(
        &config_path,
        json!({"projects_dir": projects, "repos": {}}).to_string(),
    )
    .unwrap();
    let config = crate::config::Config::load(&config_path).unwrap();
    let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
    let runner = crate::runner::Runner::new(
        config,
        client,
        crate::state::State::open(&tmp.0.join("state")).unwrap(),
    );
    let entry = json!({"bot": bot, "repository": "org/cache-bot", "config": {}, "generation": 1});
    let path = projects.join("cache-bot");

    // No GitHub access here: the first try is recorded as this bot's problem.
    let first = runner.fetch_repository(&bot, &entry, &path).await;
    assert!(!first.is_empty());

    // The folder becomes a link into the install, which the repository-identity checks refuse. Inside the
    // retry window the recorded answer comes back, and those checks (which run git) are never reached.
    std::os::unix::fs::symlink(crate::env::root(), &path).unwrap();
    assert_eq!(runner.fetch_repository(&bot, &entry, &path).await, first);
}

#[tokio::test]
async fn a_slow_repository_download_goes_on_beside_the_heartbeat() {
    let tmp = Tmp::new();
    let projects = tmp.0.join("workspace");
    std::fs::create_dir_all(&projects).unwrap();
    let bot = format!("slow-{}", uuid::Uuid::new_v4().simple());
    let config_path = tmp.0.join("runner.json");
    std::fs::write(
        &config_path,
        json!({"projects_dir": projects, "repos": {}, "runner_id": "r1"}).to_string(),
    )
    .unwrap();
    let config = crate::config::Config::load(&config_path).unwrap();
    let mine = config.runner_id();
    // A server that takes the call and says nothing holds the fetch open.
    let silent = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let hub = format!("http://{}", silent.local_addr().unwrap());
    let runner = std::sync::Arc::new(crate::runner::Runner::new(
        config,
        crate::client::Client::new(&hub, "t", 60, 0).unwrap(),
        crate::state::State::open(&tmp.0.join("state")).unwrap(),
    ));
    let entry = json!({"bot": bot, "repository": "org/slow-bot", "config": {}, "generation": 1, "runner_id": mine});
    let wait = std::time::Duration::from_millis(50);

    // The heartbeat goes on while the download does, and the next one starts no second.
    runner.fetch_missing(&[entry.clone()], wait).await;
    let (call, _) = silent.accept().await.unwrap();
    runner.fetch_missing(&[entry], wait).await;
    assert!(runner.fetching.lock().unwrap().contains(&bot));
    assert_eq!(
        fetchrepo::problem(&bot).unwrap(),
        "Its repository org/slow-bot is being downloaded to this computer"
    );

    // It ends by itself, asks for a heartbeat, and its answer is the bot's readiness problem.
    drop((call, silent));
    let by = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while !runner.events.take("heartbeat") {
        assert!(std::time::Instant::now() < by, "no heartbeat was asked for");
        tokio::task::yield_now().await;
    }
    assert!(runner.fetching.lock().unwrap().is_empty());
    let problem = fetchrepo::problem(&bot).unwrap();
    assert!(
        problem.starts_with("Cannot fetch org/slow-bot"),
        "{problem}"
    );
}

#[tokio::test]
async fn an_attached_worktree_is_certified_then_saved_to_a_wip_branch_when_its_task_closes() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "product");
    let workspace = tmp.0.join("ws");
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    sh(
        &base,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/org/product.git",
        ],
    );
    sh(
        &base,
        &[
            "config",
            &format!("url.{}.insteadOf", bare.display()),
            "https://github.com/org/product.git",
        ],
    );
    let tree = workspace.join("work/product");
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico/feature",
            tree.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let mut row = json!({
        "id": "link-0001", "task_id": "task-0001", "path": "work/product", "repo": "org/product",
        "branch": "tico/feature", "owner": "bot:ops", "state": "pending",
        "detail_json": json!({"checkout_state": "attached_pending"}).to_string(),
    });

    let first = worktrees::inspect(&workspace, &row, &env, None).await;
    assert_eq!(first["state"], "present", "{first}");
    assert_eq!(first["checkout_state"], "ready");
    assert_eq!(first["branch"], "tico/feature");
    assert_eq!(
        first["expected_head"].as_str().unwrap(),
        sh(&tree, &["rev-parse", "HEAD"])
    );
    // The server records the proof; the next report verifies the marker instead of certifying again.
    let mut detail = serde_json::Map::new();
    for k in ["expected_head", "checkout_target", "expected_base"] {
        detail.insert(k.into(), first[k].clone());
    }
    detail.insert("checkout_state".into(), json!("ready"));
    row["detail_json"] = json!(Value::Object(detail).to_string());
    row["state"] = json!("present");
    let again = worktrees::inspect(&workspace, &row, &env, None).await;
    assert_eq!(
        (again["state"].as_str(), again.get("error")),
        (Some("present"), None),
        "{again}"
    );

    // The task closes with unsaved work: it is pushed to a wip branch, then the worktree goes.
    std::fs::write(tree.join("draft.txt"), "half done\n").unwrap();
    row["state"] = json!("present");
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("full_name".into(), json!("org/product"));
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert!(
        matches!(removed, Ok("removed")),
        "{:?}",
        removed.err().map(|e| e.text())
    );
    assert!(!tree.exists());
    let wip = worktrees::wip_branch(&row);
    let saved = sh(
        &tmp.0,
        &[
            "--git-dir",
            bare.to_str().unwrap(),
            "show",
            &format!("{wip}:draft.txt"),
        ],
    );
    assert_eq!(saved, "half done");
}

#[tokio::test]
async fn a_finished_tasks_rebuildable_scratch_goes_and_its_notes_and_unsaved_checkouts_stay() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "product");
    let workspace = tmp.0.join("ws");
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    let folder = workspace.join("tasks/abcd1234");
    let suite = folder.join("suite-1");
    let dirty = folder.join("suite-2");
    let hidden = folder.join("suite-3");
    for tree in [&suite, &dirty, &hidden] {
        sh(
            &base,
            &[
                "worktree",
                "add",
                "-q",
                "--detach",
                tree.to_str().unwrap(),
                "origin/HEAD",
            ],
        );
    }
    std::fs::write(dirty.join("draft.txt"), "not saved\n").unwrap();
    sh(&hidden, &["update-index", "--skip-worktree", "AGENT.md"]);
    std::fs::write(hidden.join("AGENT.md"), "local edit\n").unwrap();
    let venv = folder.join("venv");
    let target = folder.join("validation/target");
    let pytest = folder.join("tmp-pytest");
    let inner = dirty.join("node_modules");
    for dir in [
        &venv,
        &target,
        &pytest.join("test_a0"),
        &inner,
        &folder.join("logs"),
    ] {
        std::fs::create_dir_all(dir).unwrap();
    }
    std::fs::write(venv.join("pyvenv.cfg"), "home = /usr/bin\n").unwrap();
    std::fs::write(
        target.join("CACHEDIR.TAG"),
        "Signature: 8a477f597d28d172789f06886806bc55\n",
    )
    .unwrap();
    std::fs::write(folder.join("logs/run.log"), "ok\n").unwrap();
    std::os::unix::fs::symlink(&venv, folder.join("linked-venv")).unwrap();

    worktrees::clear_task_scratch(&workspace, "tasks/abcd1234/product", &turn_env(&tmp.0, &[]))
        .await;

    for gone in [&venv, &target, &pytest, &inner, &suite] {
        assert!(!gone.exists(), "{} should be removed", gone.display());
    }
    assert_eq!(
        std::fs::read_to_string(folder.join("logs/run.log")).unwrap(),
        "ok\n"
    );
    assert_eq!(
        std::fs::read_to_string(dirty.join("draft.txt")).unwrap(),
        "not saved\n"
    );
    assert_eq!(
        std::fs::read_to_string(hidden.join("AGENT.md")).unwrap(),
        "local edit\n"
    );
    assert!(
        folder.join("validation").is_dir() && folder.join("linked-venv").symlink_metadata().is_ok()
    );
    // A path outside `tasks/` is never swept.
    let outside = workspace.join("work/venv");
    std::fs::create_dir_all(&outside).unwrap();
    std::fs::write(outside.join("pyvenv.cfg"), "").unwrap();
    worktrees::clear_task_scratch(&workspace, "work/product", &turn_env(&tmp.0, &[])).await;
    assert!(outside.exists());
}

#[tokio::test]
async fn a_turn_counts_only_its_own_tasks_pushes() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "product");
    let workspace = tmp.0.join("ws");
    let base = workspace.join("repos/product");
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    let (mine, theirs) = (
        workspace.join("tasks/mine/product"),
        workspace.join("tasks/theirs/product"),
    );
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico/mine",
            mine.to_str().unwrap(),
        ],
    );
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico/theirs",
            theirs.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let links = [json!({"path": "tasks/mine/product"})];
    let since = crate::util::epoch_s() as i64;
    assert_eq!(
        worktrees::pushes(&workspace, &links, since, &env).await,
        Vec::<Value>::new(),
        "nothing pushed yet"
    );
    // Another task's worktree of the same clone pushes, and this one only fetches its own branch, which someone else
    // pushed: neither is this turn's push.
    sh(&theirs, &["commit", "-q", "--allow-empty", "-m", "theirs"]);
    sh(&theirs, &["push", "-q", "-u", "origin", "HEAD"]);
    // ... and pushes to main, which this worktree tracks: a shared ref of another name is not read.
    sh(&theirs, &["push", "-q", "origin", "HEAD:main"]);
    sh(&mine, &["branch", "-q", "--set-upstream-to=origin/main"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:tico/mine"]);
    sh(&mine, &["fetch", "-q", "origin"]);
    assert_eq!(
        worktrees::pushes(&workspace, &links, since, &env).await,
        Vec::<Value>::new()
    );
    for n in ["one", "two"] {
        sh(&mine, &["commit", "-q", "--allow-empty", "-m", n]);
        sh(&mine, &["push", "-q", "-u", "origin", "HEAD"]);
    }
    let both = [links[0].clone(), json!({"path": "tasks/mine/product"})]; // named twice: counted once
    assert_eq!(
        worktrees::pushes(&workspace, &both, since, &env).await,
        vec![json!({"path": "tasks/mine/product", "count": 2})]
    );
    // A push before the turn began is not its own.
    assert_eq!(
        worktrees::pushes(&workspace, &links, since + 3600, &env).await,
        Vec::<Value>::new()
    );
}

/// A server that answers every request `{}` and records each request's method, path and JSON body.
async fn recording_server() -> (
    crate::client::Client,
    std::sync::Arc<std::sync::Mutex<Vec<(String, Value)>>>,
) {
    let (client, seen, _, _) = routed_server().await;
    (client, seen)
}

/// What the fake server answers, by "METHOD /api/v2/path": a status and a JSON body (else 200 `{}`). Status 0
/// closes the connection without an answer.
pub(crate) type Routes =
    std::sync::Arc<std::sync::Mutex<std::collections::HashMap<String, (u16, Value)>>>;

/// A fake Tico server that records each request ("METHOD /path", body) and answers from `Routes`, which a test
/// may change between calls. Returns a client for it, what it saw, its routes and its URL.
pub(crate) async fn routed_server() -> (
    crate::client::Client,
    std::sync::Arc<std::sync::Mutex<Vec<(String, Value)>>>,
    Routes,
    String,
) {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let seen = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
    let routes: Routes = Default::default();
    let (log, answers) = (seen.clone(), routes.clone());
    tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                return;
            };
            let mut got = Vec::new();
            let mut buf = vec![0u8; 65536];
            let (head, body) = loop {
                let n = sock.read(&mut buf).await.unwrap_or(0);
                got.extend_from_slice(&buf[..n]);
                let text = String::from_utf8_lossy(&got).to_string();
                if let Some(end) = text.find("\r\n\r\n") {
                    let length = text[..end]
                        .lines()
                        .find_map(|l| {
                            l.to_ascii_lowercase()
                                .strip_prefix("content-length:")
                                .map(|v| v.trim().parse::<usize>().unwrap())
                        })
                        .unwrap_or(0);
                    if got.len() >= end + 4 + length || n == 0 {
                        break (text[..end].to_string(), text[end + 4..].to_string());
                    }
                } else if n == 0 {
                    break (text, String::new());
                }
            };
            let line = head
                .lines()
                .next()
                .unwrap_or("")
                .split(' ')
                .take(2)
                .collect::<Vec<_>>()
                .join(" ");
            let (status, answer) = answers
                .lock()
                .unwrap()
                .get(&line)
                .cloned()
                .unwrap_or((200, json!({})));
            log.lock()
                .unwrap()
                .push((line, serde_json::from_str(&body).unwrap_or(Value::Null)));
            if status == 0 {
                continue;
            }
            let answer = answer.to_string();
            let reply = format!(
                "HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{answer}",
                answer.len()
            );
            let _ = sock.write_all(reply.as_bytes()).await;
            let _ = sock.shutdown().await;
        }
    });
    let url = format!("http://127.0.0.1:{port}");
    (
        crate::client::Client::new(&url, "t", 5, 0).unwrap(),
        seen,
        routes,
        url,
    )
}

#[tokio::test]
async fn a_worktree_reserved_for_a_waiting_task_is_checked_out_set_up_and_reported_ready() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "product");
    let workspace = tmp.0.join("ws");
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    sh(
        &base,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/org/product.git",
        ],
    );
    sh(
        &base,
        &[
            "config",
            &format!("url.{}.insteadOf", bare.display()),
            "https://github.com/org/product.git",
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let (client, seen) = recording_server().await;
    let row = json!({
        "id": "link-0002", "task_id": "task-0002", "path": "tasks/t2/product", "repo": "org/product",
        "branch": "tico/waited", "owner": "bot:ops", "state": "pending",
        "detail_json": json!({"checkout_state": "queued", "wait_id": "w1", "setup_pending": true}).to_string(),
    });
    // Setup runs in the new worktree without the turn's git identity or credentials.
    let mut repo = serde_json::Map::new();
    repo.insert("full_name".into(), json!("org/product"));
    repo.insert("default_branch".into(), json!("main"));
    repo.insert(
        "setup_command".into(),
        json!("test -z \"$GIT_AUTHOR_NAME\" && echo ok > ../setup-ran"),
    );

    let proof = worktrees::prepare(&workspace, &row, &mut repo, &env, &client).await;
    let (head, target, _) = proof.unwrap_or_else(|e| panic!("{}", e.text()));
    let tree = workspace.join("tasks/t2/product");
    assert_eq!(head, sh(&tree, &["rev-parse", "HEAD"]));
    assert_eq!(target, "refs/remotes/origin/main");
    assert_eq!(
        sh(&tree, &["symbolic-ref", "--short", "HEAD"]),
        "tico/waited"
    );
    assert!(workspace.join("tasks/t2/setup-ran").exists());
    let states: Vec<String> = seen
        .lock()
        .unwrap()
        .iter()
        .filter(|(l, _)| l == "PATCH /api/v2/tasks/task-0002/links/link-0002")
        .map(|(_, b)| {
            format!(
                "{}/{}",
                b["state"].as_str().unwrap(),
                b["checkout_state"].as_str().unwrap()
            )
        })
        .collect();
    assert_eq!(
        states,
        [
            "pending/initializing",
            "pending/checkout_ready",
            "pending/setup_running",
            "present/ready"
        ]
    );

    // The heartbeat's next report verifies the local proof and says present and ready.
    let mut ready = row.clone();
    ready["state"] = json!("present");
    ready["detail_json"] = json!(json!({"checkout_state": "ready", "expected_head": head, "checkout_target": target,
                                        "expected_base": seen.lock().unwrap().last().unwrap().1["expected_base"]}).to_string());
    let report = worktrees::inspect(&workspace, &ready, &env, None).await;
    assert_eq!(
        (report["state"].as_str(), report.get("error")),
        (Some("present"), None),
        "{report}"
    );

    // A failed setup is recorded once and not run again: the server tells the task instead.
    let failing = json!({
        "id": "link-0003", "task_id": "task-0003", "path": "tasks/t3/product", "repo": "org/product",
        "branch": "tico/failing", "owner": "bot:ops", "state": "pending",
        "detail_json": json!({"checkout_state": "queued", "wait_id": "w2"}).to_string(),
    });
    repo.insert("setup_command".into(), json!("exit 3"));
    let failed = worktrees::prepare(&workspace, &failing, &mut repo, &env, &client)
        .await
        .unwrap_err()
        .text();
    assert!(failed.contains("setup failed (exit 3)"), "{failed}");
    let last = seen.lock().unwrap().last().unwrap().1.clone();
    assert_eq!(
        (last["state"].as_str(), last["checkout_state"].as_str()),
        (Some("pending"), Some("setup_failed"))
    );
}

/// A workspace whose managed base clone of org/product already exists (origin is GitHub's address, read from
/// the local bare repository), as a turn finds it after the runner's first fetch.
fn workspace_with_base(root: &Path) -> PathBuf {
    let workspace = root.join("ws");
    base_clone(root, &workspace);
    workspace
}

pub(crate) fn base_clone(root: &Path, workspace: &Path) -> PathBuf {
    let (bare, _seed) = remote(root, "product");
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        root,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    sh(
        &base,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/org/product.git",
        ],
    );
    sh(
        &base,
        &[
            "config",
            &format!("url.{}.insteadOf", bare.display()),
            "https://github.com/org/product.git",
        ],
    );
    base
}

/// A turn's environment for `tico-runner worktree`: the git settings plus the variables a turn sets.
pub(crate) fn worktree_turn(root: &Path, workspace: &Path, url: &str) -> Env {
    let mut turn = turn_env(root, &[]);
    for (k, v) in [
        ("HUB_WORKSPACE", workspace.display().to_string()),
        ("HUB_BOT", "ops".into()),
        ("HUB_TASK_ID", "task-0007".into()),
        ("HUB_API_URL", url.into()),
        ("HUB_TOKEN", "attempt-token".into()),
    ] {
        turn.insert(k.into(), v);
    }
    turn
}

pub(crate) fn writable(setup: &str) -> Value {
    json!({"configured": true, "repositories": [{"full_name": "org/product", "access": "write",
           "default_branch": "main", "setup_command": setup}]})
}

/// The states a link was PATCHed through, as "state/checkout_state".
fn patched(seen: &std::sync::Mutex<Vec<(String, Value)>>, link: &str) -> Vec<String> {
    seen.lock()
        .unwrap()
        .iter()
        .filter(|(l, _)| l == &format!("PATCH /api/v2/tasks/task-0007/links/{link}"))
        .map(|(_, b)| format!("{}/{}", text_of(&b["state"]), text_of(&b["checkout_state"])))
        .collect()
}

#[tokio::test]
async fn a_turns_worktree_add_checks_out_sets_up_and_then_finds_it_ready() {
    let tmp = Tmp::new();
    let workspace = workspace_with_base(&tmp.0);
    let (_, seen, routes, url) = routed_server().await;
    let turn = worktree_turn(&tmp.0, &workspace, &url);
    let link = json!({"link_id": "link-0007", "branch": "tico/added", "path": "tasks/t7/product", "repo": "org/product",
                      "state": "pending", "checkout_state": "queued", "setup_pending": true});
    {
        let mut r = routes.lock().unwrap();
        r.insert(
            "GET /api/v2/runners/me/repositories".into(),
            (200, writable("echo ok > ../setup-ran")),
        );
        r.insert(
            "GET /api/v2/tasks/t7".into(),
            (200, json!({"task": {"id": "task-0007"}})),
        );
        r.insert(
            "POST /api/v2/tasks/task-0007/worktrees".into(),
            (200, link.clone()),
        );
    }

    // A short task id is resolved to the task's canonical id first.
    let added = worktrees::cli::run("add", "org/product", Some("t7"), &turn)
        .await
        .unwrap_or_else(|e| panic!("{}", e.to_json()));
    let tree = workspace.join("tasks/t7/product");
    assert_eq!(
        (
            added["state"].as_str(),
            added["checkout_state"].as_str(),
            added["setup_pending"].as_bool()
        ),
        (Some("present"), Some("ready"), Some(false))
    );
    assert_eq!(added["workspace_path"], json!(tree.display().to_string()));
    assert_eq!(
        sh(&tree, &["symbolic-ref", "--short", "HEAD"]),
        "tico/added"
    );
    assert!(workspace.join("tasks/t7/setup-ran").exists());
    assert_eq!(
        patched(&seen, "link-0007"),
        [
            "pending/initializing",
            "pending/checkout_ready",
            "pending/setup_running",
            "present/ready"
        ]
    );
    assert_eq!(seen.lock().unwrap()[0].0, "GET /api/v2/tasks/t7");

    // The next add finds it ready from the server's record and its local proof, and changes nothing.
    let proof = seen.lock().unwrap().last().unwrap().1.clone();
    let mut ready = link.clone();
    for k in ["expected_head", "checkout_target", "expected_base"] {
        ready[k] = proof[k].clone();
    }
    ready["state"] = json!("present");
    ready["checkout_state"] = json!("ready");
    ready["setup_pending"] = json!(false);
    routes.lock().unwrap().insert(
        "POST /api/v2/tasks/task-0007/worktrees".into(),
        (200, ready),
    );
    let before = patched(&seen, "link-0007").len();
    let again = worktrees::cli::run("add", "org/product", None, &turn)
        .await
        .unwrap_or_else(|e| panic!("{}", e.to_json()));
    assert_eq!(
        (again["state"].as_str(), again["checkout_state"].as_str()),
        (Some("present"), Some("ready"))
    );
    assert_eq!(patched(&seen, "link-0007").len(), before);

    // No runner said whose turn this is, so what it commits waits for the next turn that is given the checkout.
    commit(&tree, "one.txt");
    let held = || crate::redact::held_back(&tree, "HEAD", &[]);
    assert!(held().is_some_and(|why| why.contains("not checked")));
    assert!(crate::redact::checked(&tree, "a-next", &Default::default()).is_empty());
    assert_eq!(held(), None);
}

#[tokio::test]
async fn a_failed_setup_is_kept_until_worktree_setup_runs_it_again() {
    let tmp = Tmp::new();
    let workspace = workspace_with_base(&tmp.0);
    let (_, seen, routes, url) = routed_server().await;
    let turn = worktree_turn(&tmp.0, &workspace, &url);
    let link = json!({"link_id": "link-0008", "branch": "tico/retry", "path": "tasks/t8/product", "repo": "org/product",
                      "state": "pending", "checkout_state": "queued", "setup_pending": true});
    {
        let mut r = routes.lock().unwrap();
        r.insert(
            "GET /api/v2/runners/me/repositories".into(),
            (200, writable("exit 3")),
        );
        r.insert(
            "POST /api/v2/tasks/task-0007/worktrees".into(),
            (200, link.clone()),
        );
    }
    let failed = worktrees::cli::run("add", "org/product", None, &turn)
        .await
        .unwrap_err()
        .to_json();
    let detail = text_of(&failed["error"]["detail"]);
    assert!(detail.contains("setup failed (exit 3)"), "{failed}");
    // The checkout is there, so the link is not reset to pending: its setup_failed record stands.
    assert_eq!(
        patched(&seen, "link-0008").last().unwrap(),
        "pending/setup_failed"
    );
    assert!(workspace.join("tasks/t8/product/.git").is_file());

    let proof = seen.lock().unwrap().last().unwrap().1.clone();
    let row = json!({"id": "link-0008", "kind": "worktree", "repo": "org/product", "state": "pending",
                     "path": "tasks/t8/product", "branch": "tico/retry",
                     "detail": {"checkout_state": "setup_failed", "setup_pending": true,
                                "expected_head": proof["expected_head"], "checkout_target": proof["checkout_target"],
                                "expected_base": proof["expected_base"]}});
    {
        let mut r = routes.lock().unwrap();
        r.insert(
            "GET /api/v2/runners/me/repositories".into(),
            (200, writable("echo ok > ../setup-ran")),
        );
        r.insert(
            "GET /api/v2/tasks/task-0007/links".into(),
            (200, json!({"links": [row]})),
        );
    }
    let done = worktrees::cli::run("setup", "org/product", None, &turn)
        .await
        .unwrap_or_else(|e| panic!("{}", e.to_json()));
    assert_eq!(
        (done["state"].as_str(), done["checkout_state"].as_str()),
        (Some("present"), Some("ready"))
    );
    assert!(workspace.join("tasks/t8/setup-ran").exists());
    assert_eq!(patched(&seen, "link-0008").last().unwrap(), "present/ready");
}

#[tokio::test]
async fn an_attached_worktree_is_registered_and_certified_ready() {
    let tmp = Tmp::new();
    let workspace = workspace_with_base(&tmp.0);
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    let tree = workspace.join("tasks/t9/product");
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico/mine",
            tree.to_str().unwrap(),
            "origin/main",
        ],
    );
    let (_, seen, routes, url) = routed_server().await;
    let turn = worktree_turn(&tmp.0, &workspace, &url);
    {
        let mut r = routes.lock().unwrap();
        r.insert(
            "GET /api/v2/runners/me/repositories".into(),
            (200, writable("")),
        );
        r.insert(
            "POST /api/v2/tasks/task-0007/worktrees/attach".into(),
            (200, json!({"link_id": "link-0009", "branch": "tico/mine", "path": "tasks/t9/product", "state": "pending"})),
        );
    }
    let attached = worktrees::cli::run("attach", tree.to_str().unwrap(), None, &turn)
        .await
        .unwrap_or_else(|e| panic!("{}", e.to_json()));
    assert_eq!(
        attached["workspace_path"],
        json!(tree.display().to_string())
    );
    let seen = seen.lock().unwrap();
    let asked = seen
        .iter()
        .find(|(l, _)| l == "POST /api/v2/tasks/task-0007/worktrees/attach")
        .unwrap();
    assert_eq!(
        asked.1,
        json!({"path": "tasks/t9/product", "repo": "org/product", "branch": "tico/mine"})
    );
    let (line, body) = seen.last().unwrap();
    assert_eq!(line, "PATCH /api/v2/tasks/task-0007/links/link-0009");
    assert_eq!(
        (body["state"].as_str(), body["checkout_state"].as_str()),
        (Some("present"), Some("ready"))
    );
    assert_eq!(
        body["expected_head"],
        json!(sh(&tree, &["rev-parse", "HEAD"]))
    );
    assert_eq!(
        worktrees::read_marker(&workspace, "link-0009")
            .unwrap()
            .unwrap()["phase"],
        json!("ready")
    );
}

#[tokio::test]
async fn a_server_failure_inside_checkout_or_setup_stays_a_refusal_to_retry() {
    let tmp = Tmp::new();
    let workspace = workspace_with_base(&tmp.0);
    let (_, seen, routes, url) = routed_server().await;
    let turn = worktree_turn(&tmp.0, &workspace, &url);
    let record = "PATCH /api/v2/tasks/task-0007/links/link-0007";
    {
        let mut r = routes.lock().unwrap();
        r.insert(
            "GET /api/v2/runners/me/repositories".into(),
            (200, writable("")),
        );
        r.insert(
            "POST /api/v2/tasks/task-0007/worktrees".into(),
            (
                200,
                json!({"link_id": "link-0007", "branch": "tico/added", "path": "tasks/t7/product", "repo": "org/product",
                       "state": "pending", "checkout_state": "queued", "setup_pending": true}),
            ),
        );
        // The checkout's first record (worktrees.rs patch_checkout) is where Tico fails.
        r.insert(
            record.into(),
            (
                503,
                json!({"error": {"code": "unavailable", "detail": "Tico is busy; try again"}}),
            ),
        );
    }
    let busy = worktrees::cli::run_with_backoff("add", "org/product", None, &turn, 0.001)
        .await
        .unwrap_err()
        .to_json();
    assert_eq!(
        (
            &busy["error"]["code"],
            &busy["error"]["detail"],
            &busy["error"]["status"],
            &busy["error"]["retryable"]
        ),
        (
            &json!("unavailable"),
            &json!("Tico is busy; try again"),
            &json!(503),
            &json!(true)
        )
    );
    // The client tried it four times (three retries) before giving up.
    let tries = || {
        seen.lock()
            .unwrap()
            .iter()
            .filter(|(l, _)| l == record)
            .count()
    };
    assert_eq!(tries(), 4);

    // A connection lost on the same record is one to retry too, with the operation to retry it as.
    routes.lock().unwrap().insert(record.into(), (0, json!({})));
    let lost = worktrees::cli::run_with_backoff("add", "org/product", None, &turn, 0.001)
        .await
        .unwrap_err()
        .to_json();
    assert_eq!(
        (&lost["error"]["code"], &lost["error"]["retryable"]),
        (&json!("unavailable"), &json!(true)),
        "{lost}"
    );
    assert!(lost["error"]["operation_id"].is_string(), "{lost}");
    assert_eq!(tries(), 8);
}

#[tokio::test]
async fn worktree_refusals_keep_the_servers_words_and_say_what_is_missing() {
    let tmp = Tmp::new();
    let workspace = workspace_with_base(&tmp.0);
    let (_, seen, routes, url) = routed_server().await;
    let turn = worktree_turn(&tmp.0, &workspace, &url);

    // No bot run: nothing is asked of the server.
    let mut bare = turn.clone();
    bare.remove("HUB_WORKSPACE");
    let refused = worktrees::cli::run("add", "org/product", None, &bare)
        .await
        .unwrap_err()
        .to_json();
    assert!(
        text_of(&refused["error"]["detail"])
            .starts_with("Task worktrees need a bot run and a task"),
        "{refused}"
    );
    assert!(seen.lock().unwrap().is_empty());

    // Read-only access names what the server listed.
    routes.lock().unwrap().insert(
        "GET /api/v2/runners/me/repositories".into(),
        (200, json!({"configured": true, "repositories": [{"full_name": "org/product", "access": "read"}]})),
    );
    let refused = worktrees::cli::run("add", "org/product", None, &turn)
        .await
        .unwrap_err()
        .to_json();
    assert_eq!(
        refused["error"]["detail"],
        json!("This bot needs write access to this repository: Tico lists org/product as read-only for this run (writable here: none)")
    );

    // A wait for a free worktree slot comes back whole, so the CLI can say how to wait (exit 3).
    routes.lock().unwrap().insert(
        "GET /api/v2/runners/me/repositories".into(),
        (200, writable("")),
    );
    routes.lock().unwrap().insert(
        "POST /api/v2/tasks/task-0007/worktrees".into(),
        (
            409,
            json!({"error": {"code": "worktree_limit", "detail": "All worktree slots are in use",
                                "retryable": false, "wait": {"id": "wait-1"}}}),
        ),
    );
    let waiting = worktrees::cli::run("add", "org/product", None, &turn)
        .await
        .unwrap_err()
        .to_json();
    assert_eq!(
        (
            &waiting["error"]["code"],
            &waiting["error"]["status"],
            &waiting["error"]["wait"]
        ),
        (
            &json!("worktree_limit"),
            &json!(409),
            &json!({"id": "wait-1"})
        )
    );

    // A server without task worktrees (FastAPI's bare route miss) says so.
    routes.lock().unwrap().insert(
        "POST /api/v2/tasks/task-0007/worktrees".into(),
        (404, json!({"detail": "Not Found"})),
    );
    let old = worktrees::cli::run("add", "org/product", None, &turn)
        .await
        .unwrap_err()
        .to_json();
    assert_eq!(
        old["error"]["detail"],
        json!("The server is too old for task worktrees; update Tico")
    );
}

#[tokio::test]
async fn ticos_own_not_found_is_passed_on_not_taken_for_an_old_server() {
    let tmp = Tmp::new();
    let workspace = workspace_with_base(&tmp.0);
    let (_, _, routes, url) = routed_server().await;
    let turn = worktree_turn(&tmp.0, &workspace, &url);
    let gone = |detail: &str| {
        (
            404,
            json!({"error": {"code": "not_found", "detail": detail}}),
        )
    };
    {
        let mut r = routes.lock().unwrap();
        r.insert(
            "GET /api/v2/runners/me/repositories".into(),
            (200, writable("")),
        );
        r.insert(
            "POST /api/v2/tasks/task-0007/worktrees".into(),
            gone("Task not found"),
        );
    }
    let missing = worktrees::cli::run("add", "org/product", None, &turn)
        .await
        .unwrap_err()
        .to_json();
    assert_eq!(
        (
            &missing["error"]["code"],
            &missing["error"]["detail"],
            &missing["error"]["status"]
        ),
        (&json!("not_found"), &json!("Task not found"), &json!(404))
    );

    // The worktree's record deleted mid-turn: the first checkout record finds it gone.
    {
        let mut r = routes.lock().unwrap();
        r.insert(
            "POST /api/v2/tasks/task-0007/worktrees".into(),
            (
                200,
                json!({"link_id": "link-0007", "branch": "tico/added", "path": "tasks/t7/product", "repo": "org/product",
                       "state": "pending", "checkout_state": "queued", "setup_pending": true}),
            ),
        );
        r.insert(
            "PATCH /api/v2/tasks/task-0007/links/link-0007".into(),
            gone("Worktree not found"),
        );
    }
    let deleted = worktrees::cli::run("add", "org/product", None, &turn)
        .await
        .unwrap_err()
        .to_json();
    assert_eq!(
        (&deleted["error"]["code"], &deleted["error"]["detail"]),
        (&json!("not_found"), &json!("Worktree not found"))
    );
}

#[tokio::test]
async fn session_destinations_refuse_the_install_before_the_turn_writes() {
    use std::sync::atomic::AtomicBool;
    let tmp = Tmp::new();
    let (_, main) = remote(&tmp.0, "external-bot");
    let env = turn_env(&tmp.0, &[]);
    let templates = crate::env::root().join("templates");
    let entries = || {
        let mut names: Vec<_> = std::fs::read_dir(&templates)
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        names.sort();
        names
    };
    let before = entries();
    let registrations = sh(&main, &["worktree", "list", "--porcelain"]);
    let lane = "task:guard-task";
    for depth in ["sessions", "bot", "destination"] {
        let case = Tmp::new();
        let projects = case.0.join("workspace");
        std::fs::create_dir_all(&projects).unwrap();
        let bot = format!("guard-{}", uuid::Uuid::new_v4().simple());
        let config_path = case.0.join("runner.json");
        std::fs::write(
            &config_path,
            json!({"projects_dir": projects, "repos": {(bot.clone()): main}}).to_string(),
        )
        .unwrap();
        let config = crate::config::Config::load(&config_path).unwrap();
        let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
        let runner = crate::runner::Runner::new(
            config,
            client,
            crate::state::State::open(&case.0.join("state")).unwrap(),
        );
        let lost = AtomicBool::new(false);
        let mut attempt = json!({"id": "guard-turn", "bot": bot, "lane": lane, "config": {}});
        let mut place = runner.enter_lanes(&attempt, &lost).await.unwrap();
        assert_eq!(
            place.main_path, main,
            "the bot's checkout is valid and outside the install"
        );
        let destination = sessions::path_for(&projects, &bot, &place.task);
        let link = match depth {
            "sessions" => projects.join("sessions"),
            "bot" => destination.parent().unwrap().to_path_buf(),
            _ => destination.clone(),
        };
        std::fs::create_dir_all(link.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&templates, &link).unwrap();
        let expected = format!(
            "Repository path is inside the Tico install: {}",
            destination.display()
        );
        assert_eq!(
            runner
                .place_turn(&mut place, &mut attempt, &env, &lost)
                .await
                .unwrap_err(),
            expected
        );
        assert!(place.session_path.is_none());
        assert!(attempt.get("_session").is_none() && attempt.get("branch_sync_problem").is_none());
        assert_eq!(
            sessions::ensure(&main, &destination, &place.task, &env)
                .await
                .unwrap_err(),
            expected
        );
        drop(place);
        assert_eq!(
            runner.enter_lanes(&attempt, &lost).await.err().unwrap(),
            expected
        );
        assert_eq!(entries(), before, "nothing is created in the install");
        assert_eq!(
            sh(&main, &["worktree", "list", "--porcelain"]),
            registrations
        );
    }
}

/// A base clone with a Builder's task worktree on `tico/t1` (one commit past main) and a second bot's worktree that
/// took the same branch and rebased it onto a newer main, as `checkout -B` lets it before Git 2.44
/// (`--ignore-other-worktrees` does the same on a newer Git). Returns (builder, the commit it last had).
fn branch_moved_under_the_builder(root: &Path) -> (PathBuf, String) {
    let (bare, seed) = remote(root, "product");
    let base = root.join("base");
    sh(
        root,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    let builder = root.join("tasks").join("builder");
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            "--no-track",
            "-b",
            "tico/t1",
            builder.to_str().unwrap(),
            "origin/main",
        ],
    );
    std::fs::write(builder.join("drill.md"), "B3\n").unwrap();
    sh(&builder, &["add", "-A"]);
    sh(&builder, &["commit", "-qm", "drill"]);
    let before = sh(&builder, &["rev-parse", "HEAD"]);
    commit_and_push(&seed, "other.md", "main moved\n");
    let owner = root.join("tasks").join("release-owner");
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            "--no-track",
            "-b",
            "tico/t1-release-owner",
            owner.to_str().unwrap(),
            "origin/main",
        ],
    );
    sh(&owner, &["fetch", "-q", "origin"]);
    sh(
        &owner,
        &["checkout", "-q", "--ignore-other-worktrees", "tico/t1"],
    );
    sh(&owner, &["rebase", "-q", "origin/main"]);
    (builder, before)
}

#[tokio::test]
async fn a_branch_rebased_from_another_worktree_catches_the_builders_files_up_to_it() {
    let tmp = Tmp::new();
    let (builder, before) = branch_moved_under_the_builder(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    // HEAD moved under the Builder: its index still holds the old commit, which reads as staged changes undoing main.
    assert!(sh(&builder, &["status", "--porcelain"]).contains("other.md"));

    assert!(worktrees::catch_up_moved_branch(&builder, "link-1", &env)
        .await
        .unwrap());
    assert_eq!(sh(&builder, &["status", "--porcelain"]), "");
    assert_eq!(
        std::fs::read_to_string(builder.join("other.md")).unwrap(),
        "main moved\n"
    );
    assert_ne!(sh(&builder, &["rev-parse", "HEAD"]), before);
    // Caught up once: the next pass finds nothing to do.
    assert!(!worktrees::catch_up_moved_branch(&builder, "link-1", &env)
        .await
        .unwrap());
}

#[tokio::test]
async fn a_moved_branch_with_a_real_edit_in_the_builders_tree_is_left_as_it_is() {
    let tmp = Tmp::new();
    let (builder, _) = branch_moved_under_the_builder(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    std::fs::write(builder.join("drill.md"), "B3, edited\n").unwrap();
    let status = sh(&builder, &["status", "--porcelain"]);

    assert!(!worktrees::catch_up_moved_branch(&builder, "link-1", &env)
        .await
        .unwrap());
    assert_eq!(sh(&builder, &["status", "--porcelain"]), status);
    assert_eq!(
        std::fs::read_to_string(builder.join("drill.md")).unwrap(),
        "B3, edited\n"
    );
}

#[tokio::test]
async fn a_bots_own_staged_revert_is_not_a_moved_branch() {
    let tmp = Tmp::new();
    let (builder, _) = branch_moved_under_the_builder(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    sh(&builder, &["reset", "-q", "--hard", "HEAD"]);
    // The bot's own work: HEAD stays where it put it, and its index holds an earlier commit of the branch.
    sh(&builder, &["revert", "--no-commit", "HEAD"]);
    let status = sh(&builder, &["status", "--porcelain"]);
    assert!(!status.is_empty());

    assert!(!worktrees::catch_up_moved_branch(&builder, "link-1", &env)
        .await
        .unwrap());
    assert_eq!(sh(&builder, &["status", "--porcelain"]), status);
}

/// A released task worktree on `tico/12345678-build` whose one commit was pushed, then rebased onto a newer main from
/// elsewhere, force-pushed to the branch and merged; this tree still sits on the pre-rebase copy. Returns
/// (workspace, worktree, its link row).
fn released_tree_behind_a_rebase(
    root: &Path,
) -> (PathBuf, PathBuf, serde_json::Map<String, Value>) {
    let (bare, seed) = remote(root, "product");
    let workspace = root.join("workspace");
    let base = workspace.join("repos").join("org__product");
    std::fs::create_dir_all(workspace.join("repos")).unwrap();
    sh(
        root,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    let path = workspace.join("tasks/12345678/org__product");
    let branch = "tico/12345678-build";
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            "--no-track",
            "-b",
            branch,
            path.to_str().unwrap(),
            "origin/main",
        ],
    );
    std::fs::write(path.join("task.md"), "task\n").unwrap();
    sh(&path, &["add", "-A"]);
    sh(&path, &["commit", "-qm", "Task"]);
    sh(&path, &["push", "-q", "origin", branch]);
    commit_and_push(&seed, "other.md", "main moved\n");
    sh(&seed, &["fetch", "-q", "origin", branch]);
    sh(&seed, &["checkout", "-q", "-b", "pr", "FETCH_HEAD"]);
    sh(&seed, &["rebase", "-q", "origin/main"]);
    sh(
        &seed,
        &["push", "-q", "--force", "origin", &format!("pr:{branch}")],
    );
    sh(&seed, &["push", "-q", "origin", "pr:main"]);
    sh(&base, &["fetch", "-q", "origin"]);
    let row = json!({
        "id": "link1", "task_id": "12345678abcdef", "path": "tasks/12345678/org__product", "repo": "org/product",
        "branch": branch, "default_branch": "main", "state": "present", "release": true, "prs_finished": true
    });
    (workspace, path, row.as_object().unwrap().clone())
}

#[tokio::test]
async fn a_released_tree_on_the_pre_rebase_copy_of_a_merged_commit_is_freed() {
    let tmp = Tmp::new();
    let (workspace, path, mut row) = released_tree_behind_a_rebase(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    assert_eq!(
        sh(
            &path,
            &["rev-list", "--count", "HEAD", "--not", "--remotes=origin"]
        ),
        "1"
    );

    worktrees::act(&workspace, &mut row, "remove", &env, &[], || async { true })
        .await
        .unwrap();
    assert!(!path.exists());
}

#[tokio::test]
async fn a_released_tree_with_a_commit_nowhere_upstream_is_kept() {
    let tmp = Tmp::new();
    let (workspace, path, mut row) = released_tree_behind_a_rebase(&tmp.0);
    let env = turn_env(&tmp.0, &[]);
    std::fs::write(path.join("task.md"), "task, more\n").unwrap();
    sh(&path, &["commit", "-qam", "More"]);

    let kept = worktrees::act(&workspace, &mut row, "remove", &env, &[], || async { true })
        .await
        .unwrap_err();
    assert_eq!(
        kept.text(),
        "kept: unpushed commits; push them to free this worktree"
    );
    assert!(path.join("task.md").exists());
}

/// A repository that already has AGENTS.md and CLAUDE.md as files beside AGENT.md (the Reputation Manager template's
/// "Read AGENT.md" pointers, or a person's own AGENTS.md): AGENT.md's text still moves into AGENTS.md, a pointer gives
/// way to it, other text is kept after it, and no AGENT.md is left behind.
#[tokio::test]
async fn a_repository_with_agents_md_beside_agent_md_is_still_brought_over() {
    for (own, kept) in [
        (
            "Read AGENT.md: it is the standing instructions for this bot.\n",
            false,
        ),
        ("Answer reviews within a day.\n", true),
    ] {
        let tmp = Tmp::new();
        let (bare, seed) = remote(&tmp.0, "bot-rep");
        std::fs::write(seed.join("AGENTS.md"), own).unwrap();
        std::fs::write(
            seed.join("CLAUDE.md"),
            "Read AGENT.md: it is the standing instructions for this bot.\n",
        )
        .unwrap();
        sh(&seed, &["add", "-A"]);
        sh(&seed, &["commit", "-qm", "pointers"]);
        sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
        let main = tmp.0.join("bot-rep");
        sh(
            &tmp.0,
            &[
                "clone",
                "-q",
                bare.to_str().unwrap(),
                main.to_str().unwrap(),
            ],
        );
        let home = tmp.0.join("home");
        std::fs::create_dir_all(&home).unwrap();
        let env = turn_env(&home, &[]);
        assert!(crate::instructions::ensure(&main, &env, "Tico", false)
            .await
            .unwrap());
        assert!(!main.join("AGENT.md").exists() && !main.join("CLAUDE.md").exists());
        let agents = std::fs::read_to_string(main.join("AGENTS.md")).unwrap();
        assert!(agents.starts_with("# Ops\n"), "{agents}");
        assert_eq!(
            agents.contains("Answer reviews within a day."),
            kept,
            "{agents}"
        );
        assert!(!agents.contains("Read AGENT.md"), "{agents}");
        assert_eq!(
            sh(&main, &["status", "--porcelain"]),
            "",
            "everything is in the commit"
        );
        assert_eq!(
            sh(&main, &["ls-tree", "--name-only", "HEAD"])
                .lines()
                .filter(|n| n.ends_with(".md"))
                .collect::<Vec<_>>(),
            ["AGENTS.md"]
        );
    }
}

/// A bot repository from before AGENTS.md: its next turn's checkout gets AGENTS.md (the old text and Tico's section),
/// state.md kept under memory/archive, in one commit the turn's push sends; a second turn changes nothing.
#[tokio::test]
async fn an_old_bot_repository_is_brought_to_agents_md_in_one_pushed_commit() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-ops");
    commit_and_push(&seed, "state.md", "Working on the Acme release.\n");
    let main = tmp.0.join("bot-ops");
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let home = tmp.0.join("home");
    std::fs::create_dir_all(&home).unwrap();
    let env = turn_env(&home, &[]);
    assert!(crate::instructions::ensure(&main, &env, "Tico", false)
        .await
        .unwrap());
    assert!(!main.join("AGENT.md").exists() && !main.join("state.md").exists());
    let agents = std::fs::read_to_string(main.join("AGENTS.md")).unwrap();
    assert!(
        agents.starts_with("# Ops\n") && agents.contains(crate::instructions::START),
        "{agents}"
    );
    assert_eq!(
        std::fs::read_to_string(main.join("memory/archive/state.md")).unwrap(),
        "Working on the Acme release.\n"
    );
    assert_eq!(
        sh(&main, &["status", "--porcelain"]),
        "",
        "everything is in the commit"
    );
    assert_eq!(
        sh(&main, &["log", "--format=%s", "-1"]),
        crate::instructions::COMMIT
    );
    assert!(
        !crate::instructions::ensure(&main, &env, "Tico", false)
            .await
            .unwrap(),
        "nothing left to change"
    );
    assert_eq!(sessions::finish(&main, "run", &env, &[], true).await, "");
    sh(&main, &["push", "-q", "origin", "HEAD:main"]);
    let pushed = sh(&seed, &["ls-remote", "origin", "main"]);
    assert!(
        pushed.starts_with(&sh(&main, &["rev-parse", "HEAD"])),
        "{pushed}"
    );
    sh(&seed, &["pull", "-q", "--rebase"]);
    assert!(seed.join("AGENTS.md").is_file() && !seed.join("AGENT.md").exists());
    assert!(crate::instructions::present(&seed));
}

/// An old repository whose AGENT.md still has the old template's state.md steps: the move rewrites them to the new
/// template's steps in its one commit and keeps the bot's own lines. A repository already moved (AGENTS.md with Tico's
/// section, the steps still there) gets the same rewrite on its next turn.
#[tokio::test]
async fn the_old_templates_state_md_steps_go_in_the_move_and_the_bots_own_lines_stay() {
    const OLD_TEXT: &str = "# Builder\n\n## First message: setup\nIf `state.md` says setup has not finished, do this before any other work:\n3. Record each answer in `state.md` the moment it arrives, dated, and write `knowledge/standards.md`.\n\n## Starting a run\n1. Read `state.md`, then the task with `tico task show <id>`, including its conversation, its version and what is missing.\n\n## Ending a run\n1. Rewrite `state.md`, record durable decisions in `memory/decisions.md`, add any repeated mistake to\n   `knowledge/patterns.md`, and commit this repository.\n\nOur own rule: the owner keeps a copy of state.md in the wiki.\n";
    for moved in [false, true] {
        let tmp = Tmp::new();
        let (bare, seed) = remote(&tmp.0, "bot-builder");
        if moved {
            sh(&seed, &["mv", "AGENT.md", "AGENTS.md"]);
            let text = crate::instructions::with_section(
                OLD_TEXT,
                &crate::instructions::section("Tico", false),
            );
            std::fs::write(seed.join("AGENTS.md"), text).unwrap();
            sh(&seed, &["add", "-A"]);
            sh(&seed, &["commit", "-qm", "moved before the rewrite"]);
            sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
        } else {
            commit_and_push(&seed, "AGENT.md", OLD_TEXT);
        }
        commit_and_push(&seed, "state.md", "Working on #256.\n");
        let main = tmp.0.join("bot-builder");
        sh(
            &tmp.0,
            &[
                "clone",
                "-q",
                bare.to_str().unwrap(),
                main.to_str().unwrap(),
            ],
        );
        let home = tmp.0.join("home");
        std::fs::create_dir_all(&home).unwrap();
        let env = turn_env(&home, &[]);
        let before = sh(&main, &["rev-parse", "HEAD"]);
        assert!(crate::instructions::ensure(&main, &env, "Tico", false)
            .await
            .unwrap());
        let agents = std::fs::read_to_string(main.join("AGENTS.md")).unwrap();
        for line in [
            "If setup has not finished (Tico marks you Needs setup), do this before any other work:",
            "3. Record each answer in `knowledge/` the moment it arrives, dated, and write `knowledge/standards.md`.",
            "1. Read the task with `tico task show <id>`, including its conversation, its version and what is missing.",
            "1. Note progress on the task, record durable decisions in `memory/decisions.md`, add any repeated mistake to",
            "Our own rule: the owner keeps a copy of state.md in the wiki.",
        ] {
            assert!(agents.contains(line), "{moved}: {line}\n{agents}");
        }
        assert_eq!(agents.matches("state.md").count(), 1, "{moved}: {agents}");
        assert_eq!(sh(&main, &["status", "--porcelain"]), "", "{moved}");
        assert_eq!(
            sh(
                &main,
                &["rev-list", "--count", &format!("{}..HEAD", before.trim())]
            )
            .trim(),
            "1",
            "{moved}: one commit"
        );
        assert!(
            !crate::instructions::ensure(&main, &env, "Tico", false)
                .await
                .unwrap(),
            "{moved}: nothing left to change"
        );
    }
}

/// A repository from the employee template links AGENTS.md and CLAUDE.md to AGENT.md: AGENTS.md becomes the file
/// itself and the CLAUDE.md link goes, so Claude Code reads the instructions once.
#[tokio::test]
async fn a_template_repository_with_links_to_agent_md_gets_one_agents_md_file() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-ops");
    for name in ["AGENTS.md", "CLAUDE.md"] {
        std::os::unix::fs::symlink("AGENT.md", seed.join(name)).unwrap();
    }
    sh(&seed, &["add", "-A"]);
    sh(&seed, &["commit", "-qm", "links"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    let main = tmp.0.join("bot-ops");
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let home = tmp.0.join("home");
    std::fs::create_dir_all(&home).unwrap();
    let env = turn_env(&home, &[]);
    assert!(crate::instructions::ensure(&main, &env, "Tico", false)
        .await
        .unwrap());
    let meta = std::fs::symlink_metadata(main.join("AGENTS.md")).unwrap();
    assert!(meta.is_file(), "AGENTS.md is the file, not a link");
    assert!(std::fs::read_to_string(main.join("AGENTS.md"))
        .unwrap()
        .starts_with("# Ops\n"));
    assert!(
        std::fs::symlink_metadata(main.join("CLAUDE.md")).is_err()
            && !main.join("AGENT.md").exists()
    );
    assert_eq!(sh(&main, &["status", "--porcelain"]), "");
    assert_eq!(sh(&main, &["ls-tree", "--name-only", "HEAD"]), "AGENTS.md");
}

/// A turn's start skips the computer's push lock only where publish_history would find nothing to publish.
#[tokio::test]
async fn only_a_branch_that_tracks_its_upstream_is_published_already() {
    let tmp = Tmp::new();
    let (_bare, seed) = remote(&tmp.0, "ops");
    let env = turn_env(&tmp.0, &[]);
    let agree = |path: PathBuf| {
        let env = env.clone();
        async move {
            let quick = execute::published_already(&path, &env).await;
            let (state, _) = execute::publish_history(&path, "acme/ops", &env).await;
            (quick, state)
        }
    };
    assert_eq!(agree(seed.clone()).await, (true, "current"));
    sh(&seed, &["checkout", "-q", "-b", "local"]);
    // (publish_history would publish it, to GitHub: not run here.)
    assert!(
        !execute::published_already(&seed, &env).await,
        "a branch with no upstream"
    );
    sh(&seed, &["checkout", "-q", "--detach", "main"]);
    assert_eq!(agree(seed.clone()).await, (false, "skipped"));
    let empty = tmp.0.join("empty");
    sh(&tmp.0, &["init", "-q", empty.to_str().unwrap()]);
    assert_eq!(agree(empty).await, (false, "skipped"));
}

/// A ready checkout of `org/product` on task branch `tico/feature`, already pushed to origin, in a fresh workspace:
/// (bare remote, workspace, checkout folder, its task link row).
async fn backed_checkout(tmp: &Tmp, env: &Env) -> (PathBuf, PathBuf, PathBuf, Value) {
    backed_checkout_of(tmp, env, "product", "0001").await
}

/// A checkout of repository org/`name` (task-`n`, link-`n`), its origin led to a local bare repository.
async fn backed_checkout_of(
    tmp: &Tmp,
    env: &Env,
    name: &str,
    n: &str,
) -> (PathBuf, PathBuf, PathBuf, Value) {
    let (bare, _seed) = remote(&tmp.0, name);
    let repo = format!("org/{name}");
    let url = format!("https://github.com/{repo}.git");
    worktrees::allow_test_destination(&repo, &bare.display().to_string());
    let workspace = tmp.0.join("ws");
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder(&repo));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    sh(&base, &["remote", "set-url", "origin", &url]);
    sh(
        &base,
        &["config", &format!("url.{}.insteadOf", bare.display()), &url],
    );
    let tree = workspace.join(format!("work/{name}"));
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            "-b",
            "tico/feature",
            tree.to_str().unwrap(),
        ],
    );
    sh(&tree, &["push", "-q", "origin", "tico/feature"]);
    sh(&tree, &["fetch", "-q", "origin"]);
    let mut row = json!({
        "id": format!("link-{n}"), "task_id": format!("task-{n}"), "path": format!("work/{name}"), "repo": repo,
        "branch": "tico/feature", "owner": "bot:ops", "state": "pending",
        "detail_json": json!({"checkout_state": "attached_pending"}).to_string(),
    });
    let first = worktrees::inspect(&workspace, &row, env, None).await;
    let mut detail = serde_json::Map::new();
    for k in ["expected_head", "checkout_target", "expected_base"] {
        detail.insert(k.into(), first[k].clone());
    }
    detail.insert("checkout_state".into(), json!("ready"));
    row["detail_json"] = json!(Value::Object(detail).to_string());
    row["state"] = json!("present");
    (bare, workspace, tree, row)
}

fn commit(tree: &Path, file: &str) -> String {
    std::fs::write(tree.join(file), format!("{file}\n")).unwrap();
    sh(tree, &["add", "-A"]);
    sh(tree, &["commit", "-qm", file]);
    sh(tree, &["rev-parse", "HEAD"])
}

fn remote_head(bare: &Path, branch: &str) -> Option<String> {
    let out = std::process::Command::new("git")
        .args([
            "--git-dir",
            bare.to_str().unwrap(),
            "rev-parse",
            "--verify",
            "-q",
        ])
        .arg(format!("refs/heads/{branch}"))
        .output()
        .unwrap();
    out.status
        .success()
        .then(|| String::from_utf8_lossy(&out.stdout).trim().to_string())
}

#[tokio::test]
async fn an_unpushed_commit_is_copied_to_its_wip_branch_and_copied_again_only_once_it_moves() {
    use std::time::{Duration, Instant};
    use worktrees::{backup_due, Backup, BACKUP_EVERY};
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let wip = worktrees::wip_branch(&row);
    let now = Instant::now();

    // Nothing unpushed: nothing to copy.
    let clean = worktrees::inspect(&workspace, &row, &env, None).await;
    assert_eq!(
        (clean["state"].as_str(), clean["ahead"].as_i64()),
        (Some("present"), Some(0)),
        "{clean}"
    );
    assert_eq!(backup_due(&clean, "", None, now), None);

    // The bot commits and does not push: the next pass copies that head to the checkout's own wip/ branch.
    let head = commit(&tree, "one.txt");
    let report = worktrees::inspect(&workspace, &row, &env, None).await;
    assert_eq!(report["ahead"], 1, "{report}");
    assert_eq!(backup_due(&report, "", None, now), Some(head.clone()));
    let copied = worktrees::back_up(&workspace, &row, &head, &env, false, "").await;
    assert!(copied.is_ok(), "{:?}", copied.err().map(|e| e.text()));
    assert_eq!(remote_head(&bare, &wip), Some(head.clone()));
    // The copy is not the task branch: the commit still counts as unpushed, and the task branch did not move.
    let after = worktrees::inspect(&workspace, &row, &env, None).await;
    assert_eq!(after["ahead"], 1, "{after}");
    assert_ne!(remote_head(&bare, "tico/feature"), Some(head.clone()));

    // No new commit since the copy: no further push however long heartbeats continue.
    let last = Backup {
        head: head.clone(),
        at: Some(now),
        ..Default::default()
    };
    assert_eq!(
        backup_due(&after, &head, Some(&last), now + 6 * BACKUP_EVERY),
        None
    );
    // The server's record of the copy is enough after a restart.
    assert_eq!(backup_due(&after, &head, None, now), None);

    // A new commit is copied once five minutes have passed since the last copy, not before.
    let newer = commit(&tree, "two.txt");
    let moved = worktrees::inspect(&workspace, &row, &env, None).await;
    assert_eq!(
        backup_due(&moved, &head, Some(&last), now + Duration::from_secs(150)),
        None
    );
    assert_eq!(
        backup_due(&moved, &head, Some(&last), now + BACKUP_EVERY),
        Some(newer.clone())
    );
    worktrees::back_up(&workspace, &row, &newer, &env, false, "")
        .await
        .unwrap();
    assert_eq!(remote_head(&bare, &wip), Some(newer));
}

#[tokio::test]
async fn a_copy_that_cannot_be_pushed_says_why_keeps_the_checkout_and_is_retried_after_an_hour() {
    use std::time::{Duration, Instant};
    use worktrees::{backup_due, Backup, BACKUP_RETRY};
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let head = commit(&tree, "one.txt");
    // Origin refuses the push (here: the repository it leads to is gone).
    let gone = tmp.0.join("gone.git");
    lead_origin_to(&workspace, &bare, gone.to_str().unwrap());
    let failed = worktrees::back_up(&workspace, &row, &head, &env, false, "")
        .await
        .unwrap_err();
    let shown = worktrees::backup_error(&failed);
    assert!(
        shown.starts_with("Unpushed commits not backed up: "),
        "{shown}"
    );
    // The checkout keeps working and its report is unchanged.
    let report = worktrees::inspect(&workspace, &row, &env, None).await;
    assert_eq!(
        (report["state"].as_str(), report["ahead"].as_i64()),
        (Some("present"), Some(1)),
        "{report}"
    );
    assert_eq!(sh(&tree, &["rev-parse", "HEAD"]), head);
    // Tried again no more than once an hour, new commits or not.
    let now = Instant::now();
    let last = Backup {
        head: String::new(),
        at: Some(now),
        error: Some(shown),
        soon: false,
    };
    commit(&tree, "two.txt");
    let report = worktrees::inspect(&workspace, &row, &env, None).await;
    assert_eq!(
        backup_due(&report, "", Some(&last), now + Duration::from_secs(1800)),
        None
    );
    assert!(backup_due(&report, "", Some(&last), now + BACKUP_RETRY).is_some());
    // A restarted runner keeps the hour's wait and the reason: the failure is kept beside the worktree.
    worktrees::save_backup(&workspace, &row, Some(&last.error.clone().unwrap()), false);
    let restarted = worktrees::saved_backup(&workspace, &row);
    assert_eq!(restarted.error, last.error);
    assert!(!restarted.soon);
    assert_eq!(
        backup_due(&report, "", Some(&restarted), Instant::now()),
        None
    );
    assert!(backup_due(&report, "", Some(&restarted), Instant::now() + BACKUP_RETRY).is_some());
    // A copy that only ran out of time (a slow remote, Reviewer 2 on task #3448) is tried again at the next
    // interval, its reason still shown, and a restart keeps that.
    let slow = Backup {
        soon: true,
        ..last.clone()
    };
    assert_eq!(
        backup_due(&report, "", Some(&slow), now + worktrees::BACKUP_EVERY / 2),
        None
    );
    assert!(backup_due(&report, "", Some(&slow), now + worktrees::BACKUP_EVERY).is_some());
    worktrees::save_backup(&workspace, &row, slow.error.as_deref(), true);
    let restarted = worktrees::saved_backup(&workspace, &row);
    assert_eq!(
        (restarted.error.clone(), restarted.soon),
        (slow.error, true)
    );
    assert!(backup_due(
        &report,
        "",
        Some(&restarted),
        Instant::now() + worktrees::BACKUP_EVERY
    )
    .is_some());
    // A copy that later succeeds clears it, and a restart keeps the five minutes after it.
    worktrees::save_backup(&workspace, &row, None, false);
    let copied = worktrees::saved_backup(&workspace, &row);
    assert_eq!(copied.error, None);
    assert_eq!(backup_due(&report, "", Some(&copied), Instant::now()), None);
    assert!(backup_due(
        &report,
        "",
        Some(&copied),
        Instant::now() + worktrees::BACKUP_EVERY
    )
    .is_some());
}

#[tokio::test]
async fn a_copy_never_replaces_other_work_on_its_wip_branch() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let wip = worktrees::wip_branch(&row);
    let first = commit(&tree, "one.txt");
    // Another writer (a cleanup snapshot) put a commit outside this history on the wip/ branch.
    sh(
        &tree,
        &["checkout", "-q", "-b", "elsewhere", "origin/tico/feature"],
    );
    let other = commit(&tree, "snapshot.txt");
    sh(
        &tree,
        &["push", "-q", "origin", &format!("{other}:refs/heads/{wip}")],
    );
    sh(&tree, &["checkout", "-q", "tico/feature"]);
    let refused = worktrees::back_up(&workspace, &row, &first, &env, false, "")
        .await
        .unwrap_err();
    assert!(
        refused.text().contains("holds other work"),
        "{}",
        refused.text()
    );
    assert_eq!(remote_head(&bare, &wip), Some(other.clone()));
    // A copy of this history moves forward over the head it copied last, a rewrite included.
    worktrees::back_up(&workspace, &row, &first, &env, false, &other)
        .await
        .unwrap();
    assert_eq!(remote_head(&bare, &wip), Some(first.clone()));
    let second = commit(&tree, "two.txt");
    worktrees::back_up(&workspace, &row, &second, &env, false, "")
        .await
        .unwrap();
    assert_eq!(remote_head(&bare, &wip), Some(second));
}

/// Send origin's fetches and pushes of github.com/org/product to `to` instead of the test remote `bare`.
fn lead_origin_to(workspace: &Path, bare: &Path, to: &str) {
    worktrees::allow_test_destination("org/product", to);
    lead_origin_unchecked(workspace, bare, to);
}

/// Rewrite origin's URL in the base clone to `to` without telling the destination check it is the repository.
fn lead_origin_unchecked(workspace: &Path, bare: &Path, to: &str) {
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    sh(
        &base,
        &[
            "config",
            "--unset",
            &format!("url.{}.insteadOf", bare.display()),
        ],
    );
    sh(
        &base,
        &[
            "config",
            &format!("url.{to}.insteadOf"),
            "https://github.com/org/product.git",
        ],
    );
}

#[tokio::test]
async fn a_same_named_replacement_blocks_automatic_pushes_and_preserves_a_finished_checkout() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    sh(&tree, &["branch", "--set-upstream-to=origin/tico/feature"]);
    let old_default = sh(&tree, &["rev-parse", "origin/main"]);
    let head = commit(&tree, "old-work.txt");

    let replacement = tmp.0.join("replacement");
    sh(
        &tmp.0,
        &["init", "-qb", "main", replacement.to_str().unwrap()],
    );
    let new_default = commit(&replacement, "public.txt");
    std::fs::rename(&bare, tmp.0.join("original.git")).unwrap();
    sh(
        &tmp.0,
        &["init", "--bare", "-qb", "main", bare.to_str().unwrap()],
    );
    sh(
        &replacement,
        &["push", "-q", bare.to_str().unwrap(), "main"],
    );

    let refused = worktrees::back_up(&workspace, &row, &head, &env, false, "")
        .await
        .unwrap_err();
    assert!(refused.text().contains("unrelated history"));
    let (ahead, refused) = execute::push_repo(&tree, &env).await;
    assert_eq!(ahead, 1);
    assert!(refused.contains("unrelated history"));
    assert_eq!(sh(&tree, &["rev-parse", "origin/main"]), old_default);

    let mut action = row.as_object().unwrap().clone();
    action.insert("task_status".into(), json!("open"));
    action.insert(
        "detail_json".into(),
        json!(json!({"left_behind": "new-computer"}).to_string()),
    );
    std::fs::write(tree.join("unsaved.txt"), "keep this locally").unwrap();
    let refused = worktrees::act(&workspace, &mut action, "remove", &env, &[], || async {
        true
    })
    .await
    .unwrap_err();
    assert!(refused.text().contains("unrelated history"));

    action.insert("task_status".into(), json!("closed"));
    action.insert("_cleanup_read_only".into(), json!(true));
    for _ in 0..2 {
        let state = worktrees::act(&workspace, &mut action, "remove", &env, &[], || async {
            true
        })
        .await
        .unwrap();
        assert_eq!(state, "removed");
        assert_eq!(action["preserved_locally"], true);
    }
    assert_eq!(sh(&tree, &["rev-parse", "HEAD"]), head);
    assert_eq!(
        std::fs::read_to_string(tree.join("unsaved.txt")).unwrap(),
        "keep this locally"
    );
    assert!(
        sh(&tree, &["worktree", "list", "--porcelain"]).contains("locked Tico kept this checkout")
    );
    assert_eq!(
        sh(
            &bare,
            &["for-each-ref", "--format=%(refname) %(objectname)"]
        ),
        format!("refs/heads/main {new_default}")
    );
}

/// A rebase or merge onto the replacement would make the old commits its descendants, which the push check then lets
/// through. So each step that rewrites a session checkout refuses first, and the bot is not told to rebase it itself.
#[tokio::test]
async fn a_replaced_remote_never_takes_a_session_checkouts_old_commits() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-eng");
    let mine = tmp.0.join("mine");
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            mine.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let head = commit(&mine, "old-lesson.txt");
    std::fs::rename(&bare, tmp.0.join("original.git")).unwrap();
    let replacement = tmp.0.join("replacement");
    sh(
        &tmp.0,
        &["init", "-qb", "main", replacement.to_str().unwrap()],
    );
    let public = commit(&replacement, "public.txt");
    sh(
        &tmp.0,
        &["init", "--bare", "-qb", "main", bare.to_str().unwrap()],
    );
    sh(
        &replacement,
        &["push", "-q", bare.to_str().unwrap(), "HEAD:main"],
    );

    // Each step starts from the old commits again, so one that let them through cannot hide the next.
    let settle = || {
        let after = sh(&mine, &["rev-parse", "HEAD"]);
        sh(&mine, &["reset", "-q", "--hard", &head]);
        after
    };
    let mut steps = vec![];
    steps.push((
        "sync_shared",
        sessions::sync_shared(&mine, &env).await,
        settle(),
    ));
    let finished = sessions::finish(&mine, "run", &env, &[], true).await;
    steps.push(("finish", finished, settle()));
    steps.push(("catch_up", sessions::catch_up(&mine, &env).await, settle()));
    steps.push((
        "divergence",
        sessions::divergence(&mine, &env).await,
        settle(),
    ));
    std::fs::write(mine.join("unsaved.txt"), "keep this").unwrap();
    let unsaved = sessions::sync_shared(&mine, &env).await;
    steps.push(("sync_shared with unsaved files", unsaved, settle()));
    let through: Vec<_> = steps
        .iter()
        .filter(|(_, problem, after)| !problem.contains("shares no history") || *after != head)
        .collect();
    assert!(through.is_empty(), "{through:#?}");
    assert_ne!(execute::push_repo(&mine, &env).await.1, "");
    assert_eq!(sh(&bare, &["rev-parse", "main"]), public);

    let problem = &steps[0].1;
    let session = json!({"path": "/ws/eng", "branch": "session", "upstream": "origin/main"});
    for attempt in [
        json!({"bot": "eng", "config": {"shared": true}, "branch_sync_problem": problem}),
        json!({"bot": "eng", "config": {}, "_session": session, "branch_sync_problem": problem}),
        json!({"bot": "eng", "config": {}, "repo_sync_problem": sessions::own_sync_line(&mine, problem)}),
    ] {
        let mut lines = vec![];
        sessions::prompt_head(&attempt, &mut lines);
        let told = lines
            .iter()
            .find(|(_, l)| l.contains("shares no history"))
            .unwrap_or_else(|| panic!("nothing said about the replacement for {attempt}"));
        assert!(
            told.1.contains("Do not rebase, merge or push from it"),
            "{}",
            told.1
        );
    }
}

/// The server stops listing a preserved checkout once its link has ended, so only the lock on disk protects it when
/// another checkout of the same task is cleaned up.
#[tokio::test]
async fn cleaning_up_a_sibling_leaves_everything_in_a_locked_checkout() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "product");
    let workspace = tmp.0.join("ws");
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    let folder = workspace.join("tasks/abcd1234");
    let kept = folder.join("product");
    let sibling = folder.join("other");
    for tree in [&kept, &sibling] {
        let tree = tree.to_str().unwrap();
        sh(
            &base,
            &["worktree", "add", "-q", "--detach", tree, "origin/HEAD"],
        );
    }
    sh(&base, &["worktree", "lock", kept.to_str().unwrap()]);
    for tree in [&kept, &sibling] {
        std::fs::create_dir_all(tree.join("web/node_modules")).unwrap();
        std::fs::write(tree.join("web/node_modules/patched.js"), "local edit").unwrap();
    }

    worktrees::clear_task_scratch(&workspace, "tasks/abcd1234/gone", &turn_env(&tmp.0, &[])).await;

    assert!(!sibling.join("web/node_modules").exists());
    assert_eq!(
        std::fs::read_to_string(kept.join("web/node_modules/patched.js")).unwrap(),
        "local edit"
    );
}

#[tokio::test]
async fn a_copy_goes_only_to_the_checkouts_own_repository() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let head = commit(&tree, "one.txt");
    let wip = worktrees::wip_branch(&row);
    let (other, _) = remote(&tmp.0, "other");
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    let refused = |e: worktrees::WtErr| {
        assert!(
            e.text().contains("not this task's repository"),
            "{}",
            e.text()
        );
    };
    // A push URL sends pushes elsewhere than fetches.
    sh(
        &base,
        &["config", "remote.origin.pushurl", other.to_str().unwrap()],
    );
    refused(
        worktrees::back_up(&workspace, &row, &head, &env, true, "")
            .await
            .unwrap_err(),
    );
    // A second push URL beside the repository's own: git pushes to both.
    sh(
        &base,
        &["config", "remote.origin.pushurl", bare.to_str().unwrap()],
    );
    sh(
        &base,
        &[
            "config",
            "--add",
            "remote.origin.pushurl",
            other.to_str().unwrap(),
        ],
    );
    refused(
        worktrees::back_up(&workspace, &row, &head, &env, true, "")
            .await
            .unwrap_err(),
    );
    sh(&base, &["config", "--unset-all", "remote.origin.pushurl"]);
    // A rewrite leading origin's own URL to another repository (QA, task #3448): origin still names the right one.
    lead_origin_unchecked(&workspace, &bare, other.to_str().unwrap());
    refused(
        worktrees::back_up(&workspace, &row, &head, &env, true, "")
            .await
            .unwrap_err(),
    );
    assert_eq!(remote_head(&other, &wip), None);
    assert_eq!(remote_head(&bare, &wip), None);
    // An origin naming another repository is refused before anything is sent.
    lead_origin_to(&workspace, other.as_path(), bare.to_str().unwrap());
    sh(
        &base,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/org/other.git",
        ],
    );
    refused(
        worktrees::back_up(&workspace, &row, &head, &env, false, "")
            .await
            .unwrap_err(),
    );
    assert_eq!(remote_head(&other, &wip), None);
    assert_eq!(remote_head(&bare, &wip), None);
}

#[tokio::test]
async fn a_copy_is_not_published_work() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (_bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let wip = worktrees::wip_branch(&row);
    let head = commit(&tree, "one.txt");
    worktrees::back_up(&workspace, &row, &head, &env, false, "")
        .await
        .unwrap();
    // A fetch brings the copy in as origin/wip/...: the commit is still unpushed to the task branch.
    sh(
        &tree,
        &[
            "fetch",
            "-q",
            "origin",
            &format!("refs/heads/{wip}:refs/remotes/origin/{wip}"),
        ],
    );
    assert_eq!(
        worktrees::inspect(&workspace, &row, &env, None).await["ahead"].as_i64(),
        Some(1)
    );
    // Even with the branch set to track that copy (follow-up review of task #3448).
    sh(
        &tree,
        &["branch", "--set-upstream-to", &format!("origin/{wip}")],
    );
    // An open task's checkout released with that commit only on the copy is kept.
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("full_name".into(), json!("org/product"));
    action_row.insert("release".into(), json!(true));
    let kept = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await
    .unwrap_err();
    assert!(kept.text().contains("unpushed commits"), "{}", kept.text());
    assert!(tree.exists());
}

/// A commit a turn held back for the secret in it leaves the computer by no other way either: not as its checkout's
/// copy on origin, and not when the checkout is cleaned up, which keeps it.
#[tokio::test]
async fn a_commit_held_back_for_a_secret_is_not_copied_or_saved_by_cleanup() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let since = crate::redact::head(&tree);
    std::fs::write(tree.join("key.txt"), "key=granted-secret-value\n").unwrap();
    sh(&tree, &["add", "-A"]);
    sh(&tree, &["commit", "-qm", "Key"]);
    let turn = crate::redact::Redactor::new(&["granted-secret-value".into()]);
    assert!(turn.scrub_tree(&tree, &since).committed);
    let head = commit(&tree, "one.txt");

    let copied = worktrees::back_up(&workspace, &row, &head, &env, false, "").await;
    assert_eq!(remote_head(&bare, &worktrees::wip_branch(&row)), None);
    assert!(copied.unwrap_err().text().contains("holds a secret"));

    for closed in [false, true] {
        let mut action_row = row.as_object().unwrap().clone();
        action_row.insert("full_name".into(), json!("org/product"));
        action_row.insert("task_closed".into(), json!(closed));
        let kept = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
            true
        })
        .await;
        let sent = sh(&bare, &["log", "-p", "--all"]);
        assert!(!sent.contains("granted-secret-value"), "{sent}");
        assert!(kept.unwrap_err().text().contains("holds a secret"));
        assert!(tree.exists());
    }
}

/// What a turn committed before it was cut off is not copied, nor saved by cleanup, until a turn granted the same has
/// looked through it.
#[tokio::test]
async fn commits_nobody_has_checked_are_not_copied_or_saved_by_cleanup() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let granted = std::collections::BTreeSet::from(["cred-acme".to_string()]);
    crate::redact::mark(&tree, "a-cut-off", &granted);
    let head = commit(&tree, "one.txt");
    let wip = worktrees::wip_branch(&row);

    let copied = worktrees::back_up(&workspace, &row, &head, &env, false, "").await;
    assert!(copied.unwrap_err().text().contains("not checked"));
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("full_name".into(), json!("org/product"));
    action_row.insert("task_closed".into(), json!(true));
    let open = || async { true };
    let kept = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], open).await;
    assert!(kept.unwrap_err().text().contains("not checked"));
    assert_eq!(remote_head(&bare, &wip), None);

    assert_eq!(
        crate::redact::checked(&tree, "a-next", &Default::default()).len(),
        1
    );
    assert!(crate::redact::checked(&tree, "a-last", &granted).is_empty());
    worktrees::back_up(&workspace, &row, &head, &env, false, "")
        .await
        .unwrap();
    assert_eq!(remote_head(&bare, &wip), Some(head));
}

/// A copy held back for a look costs the remote nothing. Once a turn has looked, the next interval makes it, also after
/// a restart.
#[tokio::test]
async fn a_copy_held_back_for_a_look_is_made_at_the_next_interval_after_it() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, mut row) = backed_checkout(&tmp, &env).await;
    let granted = std::collections::BTreeSet::from(["cred-acme".to_string()]);
    crate::redact::mark(&tree, "a-cut-off", &granted);
    let head = commit(&tree, "one.txt");
    let wip = worktrees::wip_branch(&row);
    row["task_status"] = json!("open");
    let (client, _, routes, _) = routed_server().await;
    routes.lock().unwrap().extend([
        (
            "GET /api/v2/runners/me/worktrees".to_string(),
            (200, json!({"worktrees": [row]})),
        ),
        (
            "POST /api/v2/runners/me/worktrees/link-0001/token".to_string(),
            (200, json!({"configured": false})),
        ),
    ]);
    let host: std::sync::Arc<dyn worktrees::Host> = std::sync::Arc::new(test_lanes(&workspace));
    let pass_after_a_start = || async {
        let manager = std::sync::Arc::new(worktrees::Worktrees::new(&workspace, client.clone()));
        manager.clone().sync(host.clone(), vec![]).await;
        manager.copied("link-0001").await;
    };
    pass_after_a_start().await;
    let held = worktrees::saved_backup(&workspace, &row);
    assert!(held.error.unwrap().contains("not checked"));
    assert_eq!(remote_head(&bare, &wip), None);

    assert!(crate::redact::checked(&tree, "a-last", &granted).is_empty());
    // An interval goes by.
    let file = PathBuf::from(sh(&tree, &["rev-parse", "--absolute-git-dir"])).join("tico-backup");
    let saved = std::fs::read_to_string(&file).unwrap();
    let digits = saved.find(|c: char| !c.is_ascii_digit()).unwrap();
    let at = saved[..digits].parse::<u64>().unwrap() - worktrees::BACKUP_EVERY.as_secs();
    std::fs::write(&file, format!("{at}{}", &saved[digits..])).unwrap();
    pass_after_a_start().await;
    assert_eq!(remote_head(&bare, &wip), Some(head));
}

/// Cleanup would commit what a turn left in files when it was cut off. Nobody knows that turn's secrets any more.
#[tokio::test]
async fn files_a_turn_that_was_cut_off_left_are_not_saved_by_cleanup() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let granted = std::collections::BTreeSet::from(["cred-acme".to_string()]);
    crate::redact::mark(&tree, "a-cut-off", &granted);
    std::fs::write(tree.join("draft.txt"), "key=synthetic-value\n").unwrap();
    let wip = worktrees::wip_branch(&row);
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("full_name".into(), json!("org/product"));
    action_row.insert("task_closed".into(), json!(true));
    let open = || async { true };
    let kept = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], open).await;
    assert!(kept.unwrap_err().text().contains("not checked"));
    assert_eq!(remote_head(&bare, &wip), None);
    assert!(tree.join("draft.txt").exists());

    assert!(crate::redact::checked(&tree, "a-last", &granted).is_empty());
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], open).await;
    assert_eq!(removed.map_err(|e| e.text()), Ok("removed"));
    assert!(remote_head(&bare, &wip).is_some());
}

/// A remote that takes connections and never answers: its URL and a signal for each connection it holds.
async fn stalled_remote() -> (
    String,
    tokio::sync::mpsc::UnboundedReceiver<()>,
    tokio::task::JoinHandle<()>,
) {
    let stalled = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}/product.git", stalled.local_addr().unwrap());
    let (reached, reached_rx) = tokio::sync::mpsc::unbounded_channel();
    let holder = tokio::spawn(async move {
        let mut open = vec![];
        while let Ok((socket, _)) = stalled.accept().await {
            open.push(socket);
            let _ = reached.send(());
        }
    });
    (url, reached_rx, holder)
}

#[tokio::test]
async fn a_stalled_remote_keeps_the_checkout_without_blocking_local_git() {
    use std::time::Duration;
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    crate::gitlocks::own(std::slice::from_ref(&workspace));
    let head = commit(&tree, "one.txt");
    sh(&tree, &["push", "-q", "origin", "tico/feature"]);
    sh(&tree, &["fetch", "-q", "origin"]);
    let (held, mut reached, holder) = stalled_remote().await;
    lead_origin_to(&workspace, &bare, &held);
    // A copy is talking to the stalled remote...
    let copying = {
        let (workspace, row, env, head) =
            (workspace.clone(), row.clone(), env.clone(), head.clone());
        tokio::spawn(
            async move { worktrees::back_up(&workspace, &row, &head, &env, false, "").await },
        )
    };
    tokio::time::timeout(Duration::from_secs(60), reached.recv())
        .await
        .expect("the copy never reached the remote");
    // ...while the repository's gated Git work goes on (the gate gives up after ten seconds).
    worktrees::git(&tree, &env, &["status", "--porcelain"], true)
        .await
        .unwrap();
    assert!(!copying.is_finished());
    // Cached tracking refs cannot prove that the remote still has this checkout's history.
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("full_name".into(), json!("org/product"));
    action_row.insert("task_status".into(), json!("closed"));
    let result = tokio::time::timeout(
        Duration::from_secs(30),
        worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
            true
        }),
    )
    .await
    .expect("cleanup waited too long for the remote");
    assert!(matches!(result, Err(worktrees::WtErr::Os(ref error)) if error == "TimeoutExpired"));
    assert_eq!(sh(&tree, &["rev-parse", "HEAD"]), head);
    assert_eq!(action_row.get("preserved_locally"), None);
    copying.abort();
    holder.abort();
}

#[tokio::test]
async fn a_stalled_copy_holds_back_neither_the_next_pass_nor_its_reports() {
    use std::time::Duration;
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    commit(&tree, "one.txt");
    // A remote that takes the push and never answers.
    let stalled = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let held = format!("http://{}/product.git", stalled.local_addr().unwrap());
    let (reached, mut reached_rx) = tokio::sync::mpsc::unbounded_channel();
    let holder = tokio::spawn(async move {
        let mut open = vec![];
        while let Ok((socket, _)) = stalled.accept().await {
            open.push(socket);
            let _ = reached.send(());
        }
    });
    lead_origin_to(&workspace, &bare, &held);
    let (client, seen, routes, _) = routed_server().await;
    let mut row = row;
    row["task_status"] = json!("open");
    routes.lock().unwrap().insert(
        "GET /api/v2/runners/me/worktrees".into(),
        (200, json!({"worktrees": [row]})),
    );
    routes.lock().unwrap().insert(
        "POST /api/v2/runners/me/worktrees/link-0001/token".into(),
        (200, json!({"configured": false})),
    );
    let manager = std::sync::Arc::new(worktrees::Worktrees::new(&workspace, client));
    let host: std::sync::Arc<dyn worktrees::Host> = std::sync::Arc::new(test_lanes(&workspace));
    for pass in 0..2 {
        tokio::time::timeout(
            Duration::from_secs(60),
            manager.clone().sync(host.clone(), vec![]),
        )
        .await
        .unwrap_or_else(|_| panic!("pass {pass} waited for the copy"));
        if pass == 0 {
            // The copy's push reached the remote, which holds it.
            tokio::time::timeout(Duration::from_secs(60), reached_rx.recv())
                .await
                .expect("the copy never reached the remote");
        }
        assert!(manager.backing_up(), "the copy is still pushing");
        let reports = manager.latest();
        assert_eq!(reports.len(), 1);
        assert_eq!(
            (reports[0]["state"].as_str(), reports[0]["ahead"].as_i64()),
            (Some("present"), Some(1))
        );
    }
    // One round at a time: the second pass started no second copy.
    let tokens = seen
        .lock()
        .unwrap()
        .iter()
        .filter(|(line, _)| line.ends_with("/token"))
        .count();
    assert_eq!(tokens, 1);
    holder.abort();
}

#[tokio::test]
async fn a_stalled_copy_holds_back_no_other_checkouts_copy() {
    use std::time::Duration;
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let (other_bare, _, other_tree, other_row) =
        backed_checkout_of(&tmp, &env, "second", "0002").await;
    commit(&tree, "one.txt");
    let other_head = commit(&other_tree, "two.txt");
    let (held, mut reached, holder) = stalled_remote().await;
    lead_origin_to(&workspace, &bare, &held);
    let (client, _, routes, _) = routed_server().await;
    let rows: Vec<Value> = [row, other_row.clone()]
        .into_iter()
        .map(|mut r| {
            r["task_status"] = json!("open");
            r
        })
        .collect();
    routes.lock().unwrap().insert(
        "GET /api/v2/runners/me/worktrees".into(),
        (200, json!({ "worktrees": rows })),
    );
    for link in ["link-0001", "link-0002"] {
        routes.lock().unwrap().insert(
            format!("POST /api/v2/runners/me/worktrees/{link}/token"),
            (200, json!({"configured": false})),
        );
    }
    let manager = std::sync::Arc::new(worktrees::Worktrees::new(&workspace, client));
    let host: std::sync::Arc<dyn worktrees::Host> = std::sync::Arc::new(test_lanes(&workspace));
    tokio::time::timeout(Duration::from_secs(60), manager.clone().sync(host, vec![]))
        .await
        .expect("the pass waited for the copies");
    tokio::time::timeout(Duration::from_secs(60), reached.recv())
        .await
        .expect("the first copy never reached its remote");
    // The first copy is held; the second checkout's copy lands all the same.
    tokio::time::timeout(Duration::from_secs(60), manager.copied("link-0002"))
        .await
        .expect("the second copy waited behind the first");
    assert_eq!(
        remote_head(&other_bare, &worktrees::wip_branch(&other_row)),
        Some(other_head)
    );
    assert!(manager.backing_up(), "the first copy is still pushing");
    holder.abort();
}

#[tokio::test]
async fn a_healthy_copy_behind_more_stalled_ones_than_slots_still_lands_within_minutes() {
    // Follow-up review of task #3448: each copy holds a slot for its whole attempt, so a deadline per copy is what
    // bounds the wait of the ones queued behind stalled remotes.
    use std::time::Duration;
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (held, mut reached, holder) = stalled_remote().await;
    let mut rows = vec![];
    for n in 1..=9 {
        let name = format!("stalled{n}");
        let (bare, workspace, tree, row) =
            backed_checkout_of(&tmp, &env, &name, &format!("{n:04}")).await;
        commit(&tree, "one.txt");
        let repo = format!("org/{name}");
        let base = workspace
            .join("repos")
            .join(crate::repositories::base_folder(&repo));
        sh(
            &base,
            &[
                "config",
                "--unset",
                &format!("url.{}.insteadOf", bare.display()),
            ],
        );
        sh(
            &base,
            &[
                "config",
                &format!("url.{held}.insteadOf"),
                &format!("https://github.com/{repo}.git"),
            ],
        );
        worktrees::allow_test_destination(&repo, &held);
        rows.push(row);
    }
    let first_stalled = rows[0].clone();
    let (healthy_bare, workspace, healthy_tree, healthy) =
        backed_checkout_of(&tmp, &env, "healthy", "0100").await;
    let healthy_head = commit(&healthy_tree, "one.txt");
    rows.push(healthy.clone());
    let (client, _, routes, _) = routed_server().await;
    for row in &rows {
        routes.lock().unwrap().insert(
            format!(
                "POST /api/v2/runners/me/worktrees/{}/token",
                text_of(&row["id"])
            ),
            (200, json!({"configured": false})),
        );
    }
    let rows: Vec<Value> = rows
        .into_iter()
        .map(|mut r| {
            r["task_status"] = json!("open");
            r
        })
        .collect();
    routes.lock().unwrap().insert(
        "GET /api/v2/runners/me/worktrees".into(),
        (200, json!({ "worktrees": rows })),
    );
    let manager = std::sync::Arc::new(worktrees::Worktrees::new(&workspace, client));
    manager.set_copy_deadline(Duration::from_secs(5));
    let host: std::sync::Arc<dyn worktrees::Host> = std::sync::Arc::new(test_lanes(&workspace));
    tokio::time::timeout(Duration::from_secs(60), manager.clone().sync(host, vec![]))
        .await
        .expect("the pass waited for the copies");
    tokio::time::timeout(Duration::from_secs(60), reached.recv())
        .await
        .expect("no copy reached the stalled remote");
    // Without a deadline the healthy copy waits for a slot behind two minutes of stalled git.
    tokio::time::timeout(Duration::from_secs(60), manager.copied("link-0100"))
        .await
        .expect("the healthy copy waited behind the stalled ones");
    assert_eq!(
        remote_head(&healthy_bare, &worktrees::wip_branch(&healthy)),
        Some(healthy_head)
    );
    // A stalled copy that ran out of time is tried again at the next interval, not after BACKUP_RETRY.
    tokio::time::timeout(Duration::from_secs(60), manager.copied("link-0001"))
        .await
        .expect("the stalled copy outlived its deadline");
    let slow = worktrees::saved_backup(&workspace, &first_stalled);
    assert!(slow.soon && slow.error.is_some(), "{slow:?}");
    holder.abort();
}

#[tokio::test]
async fn a_wip_copy_survives_removal_even_once_the_default_branch_holds_its_work() {
    // Chris on task #3448: a backup branch is never deleted automatically; it stays until someone prunes it.
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let wip = worktrees::wip_branch(&row);
    let head = commit(&tree, "one.txt");
    worktrees::back_up(&workspace, &row, &head, &env, false, "")
        .await
        .unwrap();
    // The bot pushes its branch, it merges, then the task finishes and its checkout is removed.
    sh(&tree, &["push", "-q", "origin", "tico/feature"]);
    sh(&tree, &["push", "-q", "origin", "HEAD:refs/heads/main"]);
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("full_name".into(), json!("org/product"));
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert!(
        matches!(removed, Ok("removed")),
        "{:?}",
        removed.err().map(|e| e.text())
    );
    assert_eq!(remote_head(&bare, &wip), Some(head.clone()));
    assert_eq!(remote_head(&bare, "tico/feature"), Some(head));
}

#[tokio::test]
async fn a_checkout_rebuilt_on_a_fresh_disk_starts_from_its_wip_copy_not_the_older_task_branch() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let head = commit(&tree, "one.txt");
    worktrees::back_up(&workspace, &row, &head, &env, false, "")
        .await
        .unwrap();
    assert_ne!(remote_head(&bare, "tico/feature"), Some(head.clone()));
    // The machine is made again: a new workspace with only what reached origin.
    let fresh = tmp.0.join("fresh");
    let base = fresh
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    sh(
        &base,
        &[
            "remote",
            "set-url",
            "origin",
            "https://github.com/org/product.git",
        ],
    );
    sh(
        &base,
        &[
            "config",
            &format!("url.{}.insteadOf", bare.display()),
            "https://github.com/org/product.git",
        ],
    );
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("full_name".into(), json!("org/product"));
    action_row.insert("state".into(), json!("pending"));
    let restored = worktrees::act(&fresh, &mut action_row, "restore", &env, &[], || async {
        false
    })
    .await;
    assert!(
        matches!(restored, Ok("present")),
        "{:?}",
        restored.err().map(|e| e.text())
    );
    assert_eq!(
        sh(&fresh.join("work/product"), &["rev-parse", "HEAD"]),
        head
    );
}

/// The server still names the default branch `master`; GitHub and this computer's mirror have only `main`.
#[tokio::test]
async fn a_restore_is_recorded_from_the_branch_the_mirror_follows_after_a_rename() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, mut row) = backed_checkout(&tmp, &env).await;
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    let mirror = workspace.join("mirrors/org__product.git");
    std::fs::create_dir_all(mirror.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            "--bare",
            "--single-branch",
            bare.to_str().unwrap(),
            mirror.to_str().unwrap(),
        ],
    );
    // GitHub's address leads to a local path, which a mirror's fetch refuses: the refresh answers from the mirror
    // as it is, without touching the network.
    sh(
        &mirror,
        &[
            "config",
            &format!("url.{}.insteadOf", bare.display()),
            "https://github.com/org/product.git",
        ],
    );
    row["task_status"] = json!("open");
    row["state"] = json!("removed");
    let (client, seen, routes, _) = routed_server().await;
    {
        let mut r = routes.lock().unwrap();
        r.insert(
            "GET /api/v2/runners/me/worktrees".into(),
            (200, json!({"worktrees": [row]})),
        );
        r.insert(
            "POST /api/v2/runners/me/worktrees/link-0001/token".into(),
            (200, json!({"configured": true, "token": "fixture-token"})),
        );
        r.insert(
            "GET /api/v2/runners/me/repositories".into(),
            (
                200,
                json!({"repositories": [{"full_name": "org/product", "default_branch": "master"}]}),
            ),
        );
    }
    let manager = std::sync::Arc::new(worktrees::Worktrees::new(&workspace, client));
    let host: std::sync::Arc<dyn worktrees::Host> = std::sync::Arc::new(test_lanes(&workspace));
    // Made again first, and then found already there, which returns before the base clone is read.
    for there in [false, true] {
        if !there {
            sh(&base, &["worktree", "remove", tree.to_str().unwrap()]);
        }
        assert_eq!(tree.exists(), there);
        seen.lock().unwrap().clear();
        manager
            .clone()
            .sync(
                host.clone(),
                vec![json!({"link_id": "link-0001", "action": "restore"})],
            )
            .await;
        let reports = manager.latest();
        assert!(
            reports[0]["error"].is_null(),
            "there: {there}: {}",
            reports[0]
        );
        let states: Vec<String> = seen
            .lock()
            .unwrap()
            .iter()
            .filter(|(line, _)| line == "PATCH /api/v2/tasks/task-0001/links/link-0001")
            .map(|(_, body)| text_of(&body["checkout_state"]))
            .collect();
        assert_eq!(states, ["checkout_ready"], "there: {there}");
        assert_eq!(
            sh(&base, &["symbolic-ref", "refs/remotes/origin/HEAD"]),
            "refs/remotes/origin/main"
        );
        assert!(tree.join("AGENT.md").exists());
    }
}

/// A finished task's checkout that cleanup removed (restore on reopen) and a later write left a plain folder at its
/// path, holding `files` (relative path, contents); returns the workspace, the checkout path, the branch head and
/// the action row a reopen sends.
async fn leftover_folder(
    tmp: &Tmp,
    env: &Env,
    files: &[(&str, &str)],
) -> (PathBuf, PathBuf, String, serde_json::Map<String, Value>) {
    let (_bare, workspace, tree, row) = backed_checkout(tmp, env).await;
    let head = commit(&tree, "one.txt");
    sh(&tree, &["push", "-q", "origin", "tico/feature"]);
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    sh(&base, &["worktree", "remove", tree.to_str().unwrap()]);
    for (name, body) in files {
        let file = tree.join(name);
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(file, body).unwrap();
    }
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("full_name".into(), json!("org/product"));
    action_row.insert("state".into(), json!("removed"));
    (workspace, tree, head, action_row)
}

/// The folders `.left-behind/` holds beside a checkout, by name.
fn kept_beside(tree: &Path) -> Vec<String> {
    std::fs::read_dir(tree.parent().unwrap().join(".left-behind"))
        .map(|d| {
            d.flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .collect()
        })
        .unwrap_or_default()
}

#[tokio::test]
async fn a_reopened_task_gets_its_checkout_back_and_keeps_a_leftover_folders_files_beside_it() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let log = "turn 1\n\u{0}binary\u{1}tail";
    let (workspace, tree, head, mut action_row) = leftover_folder(
        &tmp,
        &env,
        &[
            ("run.log", log),
            ("node_modules/left/index.js", "x"),
            ("web/node_modules/pad/index.js", "y"),
        ],
    )
    .await;
    let restored = worktrees::act(
        &workspace,
        &mut action_row,
        "restore",
        &env,
        &[],
        || async { false },
    )
    .await;
    assert!(
        matches!(restored, Ok("present")),
        "{:?}",
        restored.err().map(|e| e.text())
    );
    assert_eq!(sh(&tree, &["rev-parse", "HEAD"]), head);
    assert_eq!(
        sh(&tree, &["symbolic-ref", "--short", "HEAD"]),
        "tico/feature"
    );
    let kept = kept_beside(&tree);
    assert_eq!(kept.len(), 1, "{kept:?}");
    assert!(kept[0].starts_with("product-"), "{kept:?}");
    let moved = tree.parent().unwrap().join(".left-behind").join(&kept[0]);
    assert_eq!(
        std::fs::read(moved.join("run.log")).unwrap(),
        log.as_bytes()
    );
    // Moved whole: build folders go only through a later, handle-bound cleanup, not this restore.
    assert!(moved.join("node_modules/left/index.js").is_file());
    assert!(moved.join("web/node_modules/pad/index.js").is_file());
    let note = text_of(&action_row["restore_source"]);
    assert!(
        note.contains(&format!(".left-behind/{}", kept[0])),
        "{note}"
    );
    assert!(note.len() <= 100, "the server takes 100 characters: {note}");
}

#[tokio::test]
async fn a_leftover_folder_with_a_broken_git_file_and_an_edit_is_kept_unchanged_while_the_checkout_comes_back(
) {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (workspace, tree, head, mut action_row) = leftover_folder(
        &tmp,
        &env,
        &[
            (".git", "gitdir: /nonexistent/worktree\n"),
            ("src/edited.rs", "fn unsaved() {}\n"),
        ],
    )
    .await;
    let restored = worktrees::act(
        &workspace,
        &mut action_row,
        "restore",
        &env,
        &[],
        || async { false },
    )
    .await;
    assert!(
        matches!(restored, Ok("present")),
        "{:?}",
        restored.err().map(|e| e.text())
    );
    assert_eq!(sh(&tree, &["rev-parse", "HEAD"]), head);
    let kept = kept_beside(&tree);
    assert_eq!(kept.len(), 1, "{kept:?}");
    let moved = tree.parent().unwrap().join(".left-behind").join(&kept[0]);
    assert_eq!(
        std::fs::read_to_string(moved.join(".git")).unwrap(),
        "gitdir: /nonexistent/worktree\n"
    );
    assert_eq!(
        std::fs::read_to_string(moved.join("src/edited.rs")).unwrap(),
        "fn unsaved() {}\n"
    );
    assert!(text_of(&action_row["restore_source"]).contains(".left-behind/"));
}

#[tokio::test]
async fn a_restore_that_cannot_move_the_leftover_folder_aside_moves_and_deletes_nothing() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (workspace, tree, _head, mut action_row) = leftover_folder(
        &tmp,
        &env,
        &[("run.log", "kept\n"), ("node_modules/a.js", "x")],
    )
    .await;
    // The rename has nowhere to go: a file already holds the name of the folder it moves into.
    std::fs::write(tree.parent().unwrap().join(".left-behind"), "not a folder").unwrap();
    let restored = worktrees::act(
        &workspace,
        &mut action_row,
        "restore",
        &env,
        &[],
        || async { false },
    )
    .await;
    let text = restored.err().map(|e| e.text()).unwrap_or_default();
    assert!(
        text.contains("Restore path already exists and is not a worktree"),
        "{text}"
    );
    assert!(
        text.len() > "Restore path already exists and is not a worktree".len(),
        "names the reason: {text}"
    );
    assert_eq!(
        std::fs::read_to_string(tree.join("run.log")).unwrap(),
        "kept\n"
    );
    assert!(tree.join("node_modules/a.js").exists());
    assert!(!tree.join(".git").exists());
}

#[tokio::test]
async fn a_restore_path_that_is_a_symlink_or_a_file_is_left_as_it_is() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (workspace, tree, _head, mut action_row) = leftover_folder(&tmp, &env, &[]).await;
    let elsewhere = tmp.0.join("elsewhere");
    std::fs::create_dir_all(&elsewhere).unwrap();
    std::fs::write(elsewhere.join("keep.txt"), "mine\n").unwrap();
    std::os::unix::fs::symlink(&elsewhere, &tree).unwrap();
    let linked = worktrees::act(
        &workspace,
        &mut action_row.clone(),
        "restore",
        &env,
        &[],
        || async { false },
    )
    .await;
    assert!(linked.is_err());
    assert!(std::fs::symlink_metadata(&tree)
        .unwrap()
        .file_type()
        .is_symlink());
    assert_eq!(
        std::fs::read_to_string(elsewhere.join("keep.txt")).unwrap(),
        "mine\n"
    );
    std::fs::remove_file(&tree).unwrap();
    std::fs::write(&tree, "a file\n").unwrap();
    let file = worktrees::act(
        &workspace,
        &mut action_row,
        "restore",
        &env,
        &[],
        || async { false },
    )
    .await;
    assert!(file.is_err());
    assert_eq!(std::fs::read_to_string(&tree).unwrap(), "a file\n");
    assert!(kept_beside(&tree).is_empty());
}

#[tokio::test]
async fn a_restore_path_holding_a_working_git_checkout_is_never_moved() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (workspace, tree, _head, mut action_row) = leftover_folder(&tmp, &env, &[]).await;
    // Someone cloned into the path: a working repository with its own history, not this task's checkout.
    let bare = tmp.0.join("product.git");
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            tree.to_str().unwrap(),
        ],
    );
    std::fs::write(tree.join("unsaved.txt"), "work\n").unwrap();
    let restored = worktrees::act(
        &workspace,
        &mut action_row,
        "restore",
        &env,
        &[],
        || async { false },
    )
    .await;
    let text = restored.err().map(|e| e.text()).unwrap_or_default();
    assert!(
        text.contains("Restore path already exists and is not a worktree"),
        "{text}"
    );
    assert_eq!(
        std::fs::read_to_string(tree.join("unsaved.txt")).unwrap(),
        "work\n"
    );
    assert!(kept_beside(&tree).is_empty());
}

#[tokio::test]
async fn a_restore_retried_after_its_checkout_was_made_keeps_it_and_still_names_the_kept_folder() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (workspace, tree, head, action_row) =
        leftover_folder(&tmp, &env, &[("run.log", "kept\n")]).await;
    let mut first = action_row.clone();
    let made = worktrees::act(&workspace, &mut first, "restore", &env, &[], || async {
        false
    })
    .await;
    assert!(
        matches!(made, Ok("present")),
        "{:?}",
        made.err().map(|e| e.text())
    );
    // The checkout is made but its record never reached the server: the next sync sends the same restore again.
    let mut again = action_row.clone();
    let retried = worktrees::act(&workspace, &mut again, "restore", &env, &[], || async {
        false
    })
    .await;
    assert!(
        matches!(retried, Ok("present")),
        "{:?}",
        retried.err().map(|e| e.text())
    );
    assert_eq!(sh(&tree, &["rev-parse", "HEAD"]), head);
    let kept = kept_beside(&tree);
    assert_eq!(
        kept.len(),
        1,
        "the checkout itself is never moved: {kept:?}"
    );
    assert_eq!(
        text_of(&again["restore_source"]),
        format!("Kept earlier files in .left-behind/{}", kept[0])
    );
}

#[tokio::test]
async fn a_restore_that_failed_after_the_move_names_the_kept_folder_when_a_later_try_succeeds() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (workspace, tree, head, action_row) =
        leftover_folder(&tmp, &env, &[("run.log", "kept\n")]).await;
    // The branch is checked out elsewhere, so `git worktree add` fails after the folder was moved.
    let base = workspace
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    let elsewhere = tmp.0.join("elsewhere");
    sh(
        &base,
        &[
            "worktree",
            "add",
            "-q",
            elsewhere.to_str().unwrap(),
            "tico/feature",
        ],
    );
    let mut first = action_row.clone();
    let failed = worktrees::act(&workspace, &mut first, "restore", &env, &[], || async {
        false
    })
    .await;
    assert!(failed.is_err());
    let kept = kept_beside(&tree);
    assert_eq!(kept.len(), 1, "{kept:?}");
    let moved = tree.parent().unwrap().join(".left-behind").join(&kept[0]);
    assert_eq!(
        std::fs::read_to_string(moved.join("run.log")).unwrap(),
        "kept\n"
    );
    sh(&base, &["worktree", "remove", elsewhere.to_str().unwrap()]);
    let mut again = action_row.clone();
    let restored = worktrees::act(&workspace, &mut again, "restore", &env, &[], || async {
        false
    })
    .await;
    assert!(
        matches!(restored, Ok("present")),
        "{:?}",
        restored.err().map(|e| e.text())
    );
    assert_eq!(sh(&tree, &["rev-parse", "HEAD"]), head);
    assert_eq!(
        text_of(&again["restore_source"]),
        format!("Kept earlier files in .left-behind/{}", kept[0])
    );
}

#[tokio::test]
async fn finished_task_cleanup_leaves_folders_a_restore_kept_untouched() {
    let tmp = Tmp::new();
    let workspace = tmp.0.join("ws");
    let kept = workspace.join("tasks/abcd1234/.left-behind/product-20261128T201000Z");
    std::fs::create_dir_all(kept.join("node_modules/a")).unwrap();
    std::fs::create_dir_all(kept.join(".venv")).unwrap();
    std::fs::write(kept.join(".venv/pyvenv.cfg"), "home = /usr/bin\n").unwrap();
    std::fs::write(kept.join("run.log"), "kept\n").unwrap();
    let elsewhere = workspace.join("tasks/abcd1234/node_modules");
    std::fs::create_dir_all(&elsewhere).unwrap();

    worktrees::clear_task_scratch(&workspace, "tasks/abcd1234/product", &turn_env(&tmp.0, &[]))
        .await;

    assert!(
        !elsewhere.exists(),
        "the rest of the task folder is still cleared"
    );
    assert!(kept.join("node_modules/a").is_dir() && kept.join(".venv/pyvenv.cfg").is_file());
    assert_eq!(
        std::fs::read_to_string(kept.join("run.log")).unwrap(),
        "kept\n"
    );
}

/// A task's worktree as a `git worktree add` stopped mid-checkout leaves it (the runner's git timeout kills the whole
/// process group): still locked "initializing", no index but its lock, some files not written yet and the one being
/// written cut short.
async fn stopped_checkout(tmp: &Path, task: &str) -> (PathBuf, PathBuf, Env) {
    let (bare, seed) = remote(tmp, "bot-ops");
    for i in 0..4 {
        std::fs::write(seed.join(format!("evidence-{i}.txt")), "x".repeat(4096)).unwrap();
    }
    sh(&seed, &["add", "-A"]);
    sh(&seed, &["commit", "-qm", "evidence"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    let projects = tmp.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(tmp, &[]);
    let session = sessions::path_for(&projects, "ops", task);
    assert_eq!(
        sessions::ensure(&main, &session, task, &env)
            .await
            .unwrap()
            .1,
        ""
    );
    let admin = PathBuf::from(sh(&session, &["rev-parse", "--absolute-git-dir"]));
    std::fs::write(admin.join("locked"), "initializing").unwrap();
    std::fs::remove_file(admin.join("index")).unwrap();
    std::fs::write(admin.join("index.lock"), "").unwrap();
    std::fs::remove_file(session.join("evidence-3.txt")).unwrap();
    std::fs::remove_file(session.join("evidence-2.txt")).unwrap();
    std::fs::write(session.join("evidence-1.txt"), "x".repeat(1000)).unwrap();
    (main, session, env)
}

#[tokio::test]
async fn a_stopped_checkout_is_never_handed_to_a_turn_or_removed() {
    let tmp = Tmp::new();
    let (main, session, env) = stopped_checkout(&tmp.0, "t1").await;
    // A turn an older runner gave the half-made checkout may have left work no check can tell from Git's own
    // half-written files: a cut-short file, a changed mode, a deleted file, a commit on the task's branch.
    std::fs::set_permissions(
        session.join("evidence-0.txt"),
        std::os::unix::fs::PermissionsExt::from_mode(0o755),
    )
    .unwrap();
    let tip = sh(&main, &["rev-parse", "tico-session/t1"]);

    let problem = sessions::ensure(&main, &session, "t1", &env)
        .await
        .unwrap()
        .1;
    assert!(problem.contains("never finished"), "{problem}");
    assert!(!sessions::remove(&main, &session, "t1", &env).await);
    assert_eq!(
        std::fs::read_to_string(session.join("evidence-1.txt")).unwrap(),
        "x".repeat(1000),
        "the cut-short file is as it was"
    );
    assert!(!session.join("evidence-2.txt").exists());
    assert_eq!(sh(&main, &["rev-parse", "tico-session/t1"]), tip);
    assert!(sh(&main, &["worktree", "list", "--porcelain"]).contains("locked initializing"));
}

#[tokio::test]
async fn a_whole_checkout_left_locked_initializing_is_unlocked_and_removed_when_finished() {
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-ops");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let session = sessions::path_for(&projects, "ops", "t1");
    sessions::ensure(&main, &session, "t1", &env).await.unwrap();
    // Git worktree remove permits ignored files. A finished task's draft still needs to be kept.
    let exclude = main.join(".git/info/exclude");
    std::fs::write(&exclude, "draft.txt\n").unwrap();
    let draft = session.join("draft.txt");
    std::fs::write(&draft, "unsaved draft").unwrap();
    assert!(!sessions::remove(&main, &session, "t1", &env).await);
    assert_eq!(std::fs::read_to_string(&draft).unwrap(), "unsaved draft");
    std::fs::remove_file(draft).unwrap();
    // Git status says nothing of an edit to a file marked this way, and a snapshot would leave it out.
    let client = crate::client::Client::new("http://127.0.0.1:9", "t", 1, 0).unwrap();
    let lanes = sessions::Lanes::new(std::sync::Arc::new(crate::repositories::Repositories::new(
        &tmp.0, &tmp.0, client,
    )));
    let state = crate::state::State::open(&tmp.0.join("state")).unwrap();
    for (mark, clear) in [
        ("--skip-worktree", "--no-skip-worktree"),
        ("--assume-unchanged", "--no-assume-unchanged"),
    ] {
        let agent = session.join("AGENT.md");
        let whole = std::fs::read_to_string(&agent).unwrap();
        sh(&session, &["update-index", mark, "AGENT.md"]);
        std::fs::write(&agent, "hidden edit").unwrap();
        assert_eq!(sh(&session, &["status", "--porcelain"]), "");
        assert!(!sessions::remove(&main, &session, "t1", &env).await);
        let freed = sessions::evict_one(
            &lanes, &state, &main, &session, "ops", "t1", false, &projects, &env,
        );
        assert_eq!(freed.await, None, "{mark}");
        assert_eq!(std::fs::read_to_string(&agent).unwrap(), "hidden edit");
        std::fs::write(&agent, whole).unwrap();
        sh(&session, &["update-index", clear, "AGENT.md"]);
    }
    // Git wrote the whole checkout and was stopped before it dropped its lock.
    let admin = PathBuf::from(sh(&session, &["rev-parse", "--absolute-git-dir"]));
    std::fs::write(admin.join("locked"), "initializing").unwrap();

    assert_eq!(
        sessions::ensure(&main, &session, "t1", &env)
            .await
            .unwrap()
            .1,
        ""
    );
    assert!(
        !admin.join("locked").exists(),
        "a turn's checkout carries no stale lock"
    );
    std::fs::write(admin.join("locked"), "initializing").unwrap();
    assert!(sessions::remove(&main, &session, "t1", &env).await);
    assert!(!session.exists());
    // With Git's index lock still in it, nothing could be committed there: it is named, not handed on or removed.
    sessions::ensure(&main, &session, "t1", &env).await.unwrap();
    std::fs::write(admin.join("locked"), "initializing").unwrap();
    std::fs::write(admin.join("index.lock"), "").unwrap();
    let problem = sessions::ensure(&main, &session, "t1", &env)
        .await
        .unwrap()
        .1;
    assert!(problem.contains("index lock"), "{problem}");
    assert!(!sessions::remove(&main, &session, "t1", &env).await);
    assert!(session.exists() && admin.join("locked").exists());
    std::fs::remove_file(admin.join("index.lock")).unwrap();
    assert!(sessions::remove(&main, &session, "t1", &env).await);
    // A lock a person set for another reason is kept.
    sessions::ensure(&main, &session, "t1", &env).await.unwrap();
    sh(
        &main,
        &[
            "worktree",
            "lock",
            "--reason",
            "keep for review",
            session.to_str().unwrap(),
        ],
    );
    assert!(!sessions::remove(&main, &session, "t1", &env).await);
    assert!(session.exists());
}

#[tokio::test]
async fn a_worktree_add_that_runs_out_of_time_leaves_no_locked_checkout_behind() {
    let tmp = Tmp::new();
    let (bare, seed) = remote(&tmp.0, "bot-ops");
    // Each file of the commit takes far longer to write than the add is given.
    std::fs::write(seed.join(".gitattributes"), "*.bin filter=slow\n").unwrap();
    std::fs::write(seed.join("a.bin"), "evidence\n").unwrap();
    std::fs::write(seed.join("b.bin"), "evidence\n").unwrap();
    sh(&seed, &["add", "-A"]);
    sh(&seed, &["commit", "-qm", "slow files"]);
    sh(&seed, &["push", "-q", "origin", "HEAD:main"]);
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    sh(&main, &["config", "filter.slow.smudge", "sleep 5; cat"]);
    sh(&main, &["config", "filter.slow.clean", "cat"]);
    let env = turn_env(&tmp.0, &[]);
    let session = sessions::path_for(&projects, "ops", "t1");

    sessions::ADD_TIMEOUT_S.with(|v| v.set(Some(2)));
    let problem = sessions::ensure(&main, &session, "t1", &env)
        .await
        .unwrap()
        .1;
    sessions::ADD_TIMEOUT_S.with(|v| v.set(None));
    assert_eq!(problem, sessions::CHECKOUT_TIMED_OUT);
    assert!(!session.exists(), "the half-written checkout went");
    assert_eq!(
        sh(&main, &["worktree", "list", "--porcelain"])
            .matches("worktree ")
            .count(),
        1
    );
    assert_eq!(sh(&main, &["branch", "--list", "tico-session/t1"]), "");

    // The task's branch from an earlier worktree, with a commit only it has, is kept when the add for it fails.
    sh(&main, &["branch", "tico-session/t2", "origin/main"]);
    sh(
        &main,
        &["worktree", "add", "-q", "../t2-old", "tico-session/t2"],
    );
    let old = projects.join("t2-old");
    std::fs::write(old.join("work.txt"), "local only\n").unwrap();
    sh(&old, &["add", "work.txt"]);
    sh(&old, &["commit", "-qm", "local only"]);
    let tip = sh(&old, &["rev-parse", "HEAD"]);
    sh(&main, &["worktree", "remove", old.to_str().unwrap()]);
    let session = sessions::path_for(&projects, "ops", "t2");
    sessions::ADD_TIMEOUT_S.with(|v| v.set(Some(2)));
    let problem = sessions::ensure(&main, &session, "t2", &env)
        .await
        .unwrap()
        .1;
    sessions::ADD_TIMEOUT_S.with(|v| v.set(None));
    assert_eq!(problem, sessions::CHECKOUT_TIMED_OUT);
    assert!(!session.exists());
    assert_eq!(sh(&main, &["rev-parse", "tico-session/t2"]), tip);
}

#[tokio::test]
async fn a_fifo_in_place_of_a_worktrees_lock_file_never_holds_up_its_turn() {
    if !crate::regular_file::in_child(
        "gittests::a_fifo_in_place_of_a_worktrees_lock_file_never_holds_up_its_turn",
    )
    .await
    {
        return;
    }
    let tmp = Tmp::new();
    let (bare, _seed) = remote(&tmp.0, "bot-ops");
    let projects = tmp.0.join("projects");
    std::fs::create_dir_all(&projects).unwrap();
    let main = projects.join("bot-ops");
    sh(
        &projects,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            main.to_str().unwrap(),
        ],
    );
    let env = turn_env(&tmp.0, &[]);
    let session = sessions::path_for(&projects, "ops", "t1");
    sessions::ensure(&main, &session, "t1", &env).await.unwrap();
    // The bot user owns the worktree's Git folder, so it can put a FIFO where the lock file goes.
    let admin = PathBuf::from(sh(&session, &["rev-parse", "--absolute-git-dir"]));
    crate::regular_file::fifo(&admin.join("locked"));

    assert_eq!(
        sessions::ensure(&main, &session, "t1", &env)
            .await
            .unwrap()
            .1,
        ""
    );
}

/// A checkout its bot left on this computer when it moved to another (task #6829), its task still open.
fn left_behind(row: &Value) -> serde_json::Map<String, Value> {
    let mut row = row.as_object().unwrap().clone();
    let mut detail = worktrees::detail(&Value::Object(row.clone()));
    detail.insert("left_behind".into(), json!("r2"));
    row.insert(
        "detail_json".into(),
        json!(Value::Object(detail).to_string()),
    );
    row.insert("task_status".into(), json!("open"));
    row.insert("full_name".into(), json!("org/product"));
    row
}

#[tokio::test]
async fn a_left_behind_checkouts_commit_goes_to_its_branch_and_its_loose_file_to_the_wip_copy() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let wip = worktrees::wip_branch(&row);
    let head = commit(&tree, "one.txt");
    std::fs::write(tree.join("two.txt"), "two\n").unwrap();
    let mut action_row = left_behind(&row);
    assert!(worktrees::closed(&Value::Object(action_row.clone())));
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert!(
        matches!(removed, Ok("removed")),
        "{:?}",
        removed.err().map(|e| e.text())
    );
    assert!(!tree.exists());
    assert_eq!(remote_head(&bare, "tico/feature"), Some(head.clone()));
    let saved = remote_head(&bare, &wip).expect("the loose file has a wip/ copy");
    let parent = std::process::Command::new("git")
        .args([
            "--git-dir",
            bare.to_str().unwrap(),
            "rev-parse",
            &format!("{saved}^"),
        ])
        .output()
        .unwrap();
    assert_eq!(String::from_utf8_lossy(&parent.stdout).trim(), head);
    let file = std::process::Command::new("git")
        .args([
            "--git-dir",
            bare.to_str().unwrap(),
            "show",
            &format!("{saved}:two.txt"),
        ])
        .output()
        .unwrap();
    assert_eq!(String::from_utf8_lossy(&file.stdout), "two\n");
}

/// Somebody deleted the folder of a checkout its bot left here. Its commits are still in the base clone, and reporting
/// it removed hands the task to the bot's new computer: they are saved first, or it is not reported removed.
#[tokio::test]
async fn a_left_behind_checkout_whose_folder_is_gone_has_its_commits_saved_before_it_counts_as_removed(
) {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let granted = std::collections::BTreeSet::from(["cred-acme".to_string()]);
    crate::redact::mark(&tree, "a-cut-off", &granted);
    let published = remote_head(&bare, "tico/feature");
    let head = commit(&tree, "one.txt");
    std::fs::remove_dir_all(&tree).unwrap();

    // Nobody has looked through what the turn that was cut off committed, so it stays on this computer.
    let mut action_row = left_behind(&row);
    let open = || async { true };
    let kept = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], open).await;
    assert!(kept.unwrap_err().text().contains("not checked"));
    assert_eq!(remote_head(&bare, "tico/feature"), published);
    assert_eq!(remote_head(&bare, &worktrees::wip_branch(&row)), None);

    assert!(crate::redact::checked(&tree, "a-last", &granted).is_empty());
    std::fs::remove_dir_all(&tree).unwrap();
    // A second time, as after a report that was lost, there is nothing left to save.
    for _ in 0..2 {
        let mut action_row = left_behind(&row);
        let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], open).await;
        assert_eq!(removed.map_err(|e| e.text()), Ok("removed"));
        assert!(!tree.exists());
        assert_eq!(remote_head(&bare, "tico/feature"), Some(head.clone()));
    }
}

/// An archived bot's checkout (task #7448) holding a file with a staged edit and a different unstaged edit on top:
/// the wip/ copy keeps both versions, the staged one in its own commit under the working-tree one. Before, the save
/// staged everything at once, so the staged text was lost when the checkout was removed.
#[tokio::test]
async fn an_archived_bots_checkout_saves_a_files_staged_and_unstaged_edits_both() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let wip = worktrees::wip_branch(&row);
    commit(&tree, "one.txt");
    std::fs::write(tree.join("one.txt"), "staged\n").unwrap();
    sh(&tree, &["add", "one.txt"]);
    std::fs::write(tree.join("one.txt"), "unstaged\n").unwrap();
    let mut action_row = left_behind(&row);
    let mut detail = worktrees::detail(&Value::Object(action_row.clone()));
    detail.insert("left_behind".into(), json!("archived"));
    action_row.insert(
        "detail_json".into(),
        json!(Value::Object(detail).to_string()),
    );
    action_row.insert("task_closed".into(), json!(true));
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert!(
        matches!(removed, Ok("removed")),
        "{:?}",
        removed.err().map(|e| e.text())
    );
    assert!(!tree.exists());
    let saved = remote_head(&bare, &wip).expect("the checkout has a wip/ copy");
    let show = |rev: String| {
        let out = std::process::Command::new("git")
            .args(["--git-dir", bare.to_str().unwrap(), "show", &rev])
            .output()
            .unwrap();
        String::from_utf8_lossy(&out.stdout).to_string()
    };
    assert_eq!(show(format!("{saved}:one.txt")), "unstaged\n");
    assert_eq!(show(format!("{saved}^:one.txt")), "staged\n");
}

#[tokio::test]
async fn a_left_behind_checkout_saved_on_its_old_computer_comes_back_with_its_loose_file_on_the_new_one(
) {
    // Task #7027, end to end on the runner: the old computer saves and removes the tree its moved bot left there; the
    // bot's new computer recovers it from the queued recovery record Tico hands it (carry_over, the same link), and
    // the commit and the file never committed are both there.
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    // It holds ignored files too (generated types, test output, notes), as every Builder checkout does.
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let published = sh(&tree, &["rev-parse", "HEAD"]);
    std::fs::write(tree.join(".gitignore"), "schema.d.ts\nci-results/\n").unwrap();
    let head = commit(&tree, "one.txt");
    std::fs::write(tree.join("schema.d.ts"), "export type A = 1;\n").unwrap();
    std::fs::create_dir_all(tree.join("ci-results")).unwrap();
    std::fs::write(tree.join("ci-results/junit.xml"), "<testsuite/>\n").unwrap();
    std::fs::write(tree.join("two.txt"), "two\n").unwrap();
    let mut action_row = left_behind(&row);
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert!(
        matches!(removed, Ok("removed")),
        "{:?}",
        removed.err().map(|e| e.text())
    );
    let saved =
        remote_head(&bare, &worktrees::wip_branch(&row)).expect("the loose file has a wip/ copy");

    // The new computer: its own workspace, the same origin.
    let url = "https://github.com/org/product.git";
    let other = tmp.0.join("ws-new");
    let base = other
        .join("repos")
        .join(crate::repositories::base_folder("org/product"));
    std::fs::create_dir_all(base.parent().unwrap()).unwrap();
    sh(
        &tmp.0,
        &[
            "clone",
            "-q",
            bare.to_str().unwrap(),
            base.to_str().unwrap(),
        ],
    );
    sh(&base, &["remote", "set-url", "origin", url]);
    sh(
        &base,
        &["config", &format!("url.{}.insteadOf", bare.display()), url],
    );
    let recovered = json!({
        "id": row["id"], "task_id": row["task_id"], "path": row["path"], "repo": "org/product",
        "branch": "tico/feature", "owner": "bot:ops", "state": "pending",
        "detail_json": json!({"checkout_state": "queued", "setup_pending": true, "recovery": {
            "branch": "tico/feature", "published_head": published, "published_heads": [published],
            "fallback_branch": "tico/task-000-recovery"}}).to_string(),
    });
    let mut repo = serde_json::Map::new();
    repo.insert("full_name".into(), json!("org/product"));
    repo.insert("default_branch".into(), json!("main"));
    let (client, _seen) = recording_server().await;
    let proof = worktrees::prepare(&other, &recovered, &mut repo, &env, &client).await;
    let (ready_head, _, _) = proof.unwrap_or_else(|e| panic!("{}", e.text()));
    let back = other.join(text_of(&row["path"]));
    assert_eq!(ready_head, saved);
    assert_eq!(sh(&back, &["rev-parse", "HEAD^"]), head);
    assert_eq!(
        sh(&back, &["symbolic-ref", "--short", "HEAD"]),
        "tico/feature"
    );
    assert_eq!(
        std::fs::read_to_string(back.join("one.txt")).unwrap(),
        "one.txt\n"
    );
    assert_eq!(
        std::fs::read_to_string(back.join("two.txt")).unwrap(),
        "two\n"
    );
}

#[tokio::test]
async fn a_left_behind_checkouts_commits_the_branch_refuses_go_to_the_wip_copy() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    let wip = worktrees::wip_branch(&row);
    let pushed = commit(&tree, "one.txt");
    sh(&tree, &["push", "-q", "origin", "tico/feature"]);
    // A local rebase: the published commit is rewritten, so the branch on GitHub refuses the new history.
    std::fs::write(tree.join("one.txt"), "one, reworked\n").unwrap();
    sh(
        &tree,
        &["commit", "-q", "-a", "--amend", "-m", "one, reworked"],
    );
    let head = sh(&tree, &["rev-parse", "HEAD"]);
    let mut action_row = left_behind(&row);
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert!(
        matches!(removed, Ok("removed")),
        "{:?}",
        removed.err().map(|e| e.text())
    );
    assert_eq!(remote_head(&bare, "tico/feature"), Some(pushed));
    assert_eq!(remote_head(&bare, &wip), Some(head));
}

/// A checkout holding ignored files: generated files the repository ignores (`schema.d.ts`), a check's output
/// (`ci-results/`, build output, like `node_modules/`), a bot's own notes (`notes.local.md`), beside one unpushed
/// commit and one loose file.
async fn checkout_with_ignored_files(
    tmp: &Tmp,
    env: &Env,
) -> (PathBuf, PathBuf, PathBuf, Value, String) {
    let (bare, workspace, tree, row) = backed_checkout(tmp, env).await;
    std::fs::write(
        tree.join(".gitignore"),
        "schema.d.ts\nci-results/\n*.local.md\nnode_modules/\n",
    )
    .unwrap();
    let head = commit(&tree, "one.txt");
    std::fs::write(tree.join("schema.d.ts"), "export type A = 1;\n").unwrap();
    std::fs::create_dir_all(tree.join("ci-results")).unwrap();
    std::fs::write(tree.join("ci-results/junit.xml"), "<testsuite/>\n").unwrap();
    std::fs::write(tree.join("notes.local.md"), "what I tried\n").unwrap();
    std::fs::create_dir_all(tree.join("node_modules/pkg")).unwrap();
    std::fs::write(tree.join("node_modules/pkg/index.js"), "x\n").unwrap();
    std::fs::write(tree.join("two.txt"), "two\n").unwrap();
    (bare, workspace, tree, row, head)
}

#[tokio::test]
async fn a_left_behind_checkout_with_ignored_files_is_saved_and_removed() {
    // Task #7027: on the Shared cloud machine each moved Builder checkout was kept for "ignored files" (build output
    // the bot never runs again), so nothing was handed over. Its commits and loose files are saved; ignored files are
    // not work and go with the tree.
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row, head) = checkout_with_ignored_files(&tmp, &env).await;
    let wip = worktrees::wip_branch(&row);
    let mut action_row = left_behind(&row);
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert!(
        matches!(removed, Ok("removed")),
        "{:?}",
        removed.err().map(|e| e.text())
    );
    assert!(!tree.exists());
    assert_eq!(remote_head(&bare, "tico/feature"), Some(head));
    let saved = remote_head(&bare, &wip).expect("the loose file has a wip/ copy");
    let files = std::process::Command::new("git")
        .args([
            "--git-dir",
            bare.to_str().unwrap(),
            "ls-tree",
            "-r",
            "--name-only",
            &saved,
        ])
        .output()
        .unwrap();
    let files = String::from_utf8_lossy(&files.stdout).to_string();
    assert!(files.lines().any(|f| f == "two.txt"), "{files}");
    assert!(
        !files.contains("schema.d.ts") && !files.contains("ci-results") && !files.contains("notes"),
        "ignored files are never pushed: {files}"
    );
    // They stay on this computer instead, in a kept folder beside the checkout; build output goes with the tree.
    let holder = tree.parent().unwrap().join(".left-behind");
    let kept: Vec<PathBuf> = std::fs::read_dir(&holder)
        .expect("a kept folder")
        .map(|e| e.unwrap().path())
        .collect();
    assert_eq!(kept.len(), 1, "{kept:?}");
    assert_eq!(
        std::fs::read_to_string(kept[0].join("notes.local.md")).unwrap(),
        "what I tried\n"
    );
    assert!(kept[0].join("schema.d.ts").is_file());
    assert!(!kept[0].join("node_modules").exists() && !kept[0].join("ci-results").exists());
    let note = action_row
        .get("restore_source")
        .map(text_of)
        .unwrap_or_default();
    assert!(
        note.starts_with("Kept earlier files in .left-behind/"),
        "{note}"
    );
}

#[tokio::test]
async fn a_left_behind_checkout_that_cannot_be_saved_keeps_its_ignored_files() {
    // The save comes first: a push GitHub refuses keeps the whole tree, ignored files included.
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (bare, workspace, tree, row, _) = checkout_with_ignored_files(&tmp, &env).await;
    std::fs::rename(&bare, bare.with_extension("gone")).unwrap();
    let mut action_row = left_behind(&row);
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert!(removed.is_err());
    assert!(tree.join("schema.d.ts").exists() && tree.join("two.txt").exists());
}

#[tokio::test]
async fn a_finished_checkout_holding_edits_git_status_leaves_out_is_kept() {
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (_, workspace, tree, row) = backed_checkout(&tmp, &env).await;
    commit(&tree, "one.txt");
    sh(&tree, &["push", "-q", "origin", "tico/feature"]);
    sh(&tree, &["update-index", "--skip-worktree", "one.txt"]);
    std::fs::write(tree.join("one.txt"), "hidden edit\n").unwrap();
    // A left-behind tree's work is copied away before it goes; this edit would be in no copy.
    let mut finished = row.as_object().unwrap().clone();
    finished.insert("task_status".into(), json!("done"));
    finished.insert("task_closed".into(), json!(true));
    finished.insert("full_name".into(), json!("org/product"));
    for mut action_row in [finished, left_behind(&row)] {
        let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
            true
        })
        .await;
        let why = removed.err().map(|e| e.text()).unwrap_or_default();
        assert!(why.starts_with("kept: files marked"), "{why}");
    }
    assert_eq!(
        std::fs::read_to_string(tree.join("one.txt")).unwrap(),
        "hidden edit\n"
    );
}

#[tokio::test]
async fn a_finished_checkout_on_its_bots_own_computer_still_keeps_ignored_files() {
    // Only a left-behind tree lets them go: on the computer the bot still runs on, they may be its own notes.
    let tmp = Tmp::new();
    let env = turn_env(&tmp.0, &[]);
    let (_, workspace, tree, row, _) = checkout_with_ignored_files(&tmp, &env).await;
    let mut action_row = row.as_object().unwrap().clone();
    action_row.insert("task_status".into(), json!("done"));
    action_row.insert("task_closed".into(), json!(true));
    action_row.insert("full_name".into(), json!("org/product"));
    let removed = worktrees::act(&workspace, &mut action_row, "remove", &env, &[], || async {
        true
    })
    .await;
    assert_eq!(
        removed.err().map(|e| e.text()).as_deref(),
        Some("kept: ignored files")
    );
    assert!(tree.join("schema.d.ts").exists());
}
