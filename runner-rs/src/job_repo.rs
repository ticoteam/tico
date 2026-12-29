//! The commit of a private repository a Pool job starts in (`tico compute run --repo --ref`).
//!
//! The hub says which repository and commit, and gives a short-lived token that only reads that repository
//! (backend/compute_jobs.py `repo_token`). The runner fetches that one commit into a folder of its own, and the job gets
//! the files through a pipe. So the token is never in the job's folder or environment, and the folder has no remote and
//! no other branch.

use std::path::Path;
use std::process::Stdio;

use serde_json::json;

use crate::client::{ApiError, Client};
use crate::gitrun;
use crate::job_user::JobUser;

const FETCH_S: u64 = 900;
const LOCAL_S: u64 = 600;
const TAKE: &str =
    r#"mkdir -p "$1" && rm -rf "$1/new" && mkdir "$1/new" && exec tar -xf - -C "$1/new""#;

/// Why there is no checkout: the hub or GitHub may give it later, or never will.
pub enum Miss {
    Later(ApiError),
    Never(String),
}

/// Put `repo` at `revision` in `folder/new`, by way of `private`, which only the runner reads. `path`: the job's.
/// `user`: who the job runs as, where that is a user of its own.
pub async fn checkout(
    client: &Client,
    path: &str,
    assigned_at: Option<&str>,
    (repo, revision): (&str, &str),
    private: &Path,
    folder: &Path,
    user: Option<&JobUser>,
) -> Result<(), Miss> {
    if !is_name(repo) || !is_commit(revision) {
        return Err(Miss::Never("It names no repository and commit".into()));
    }
    let asked = json!({"assigned_at": assigned_at});
    let granted = client
        .post(&format!("{path}/repo-token"), &asked, None)
        .await
        .map_err(|e| match (400..500).contains(&e.status) && !e.retryable {
            true => Miss::Never(format!("Its repository could not be read: {}", e.detail)),
            false => Miss::Later(e),
        })?;
    let token = granted["token"].as_str().unwrap_or_default();
    let url = format!("https://github.com/{repo}.git");
    let done = match fetch(&url, token, revision, private).await {
        Ok(()) => hand_over(private, folder, user).await,
        Err(why) => Err(why),
    };
    let _ = std::fs::remove_dir_all(private);
    done.map_err(|why| Miss::Never(format!("Its repository could not be fetched: {why}")))
}

fn is_name(repo: &str) -> bool {
    let part = |p: &str| {
        !p.is_empty()
            && !p.starts_with(['.', '-'])
            && p.chars()
                .all(|c| c.is_ascii_alphanumeric() || "._-".contains(c))
    };
    repo.split_once('/')
        .is_some_and(|(owner, name)| part(owner) && part(name))
}

fn is_commit(revision: &str) -> bool {
    revision.len() == 40 && revision.chars().all(|c| c.is_ascii_hexdigit())
}

async fn fetch(url: &str, token: &str, revision: &str, private: &Path) -> Result<(), String> {
    use std::os::unix::fs::DirBuilderExt as _;
    let _ = std::fs::remove_dir_all(private);
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(private)
        .map_err(|e| e.to_string())?;
    let mut env = crate::safegit::clean_environment(&crate::env::process_environment());
    crate::gitcred::without_credentials(&mut env);
    env.insert("GIT_LFS_SKIP_SMUDGE".into(), "1".into());
    let mut signed_in = env.clone();
    if !token.is_empty() {
        crate::gitcred::push_config(
            &mut signed_in,
            crate::gitcred::KEY,
            crate::gitcred::STATIC_HELPER,
        );
        signed_in.insert("GH_TOKEN".into(), token.into());
    }
    let said = |ran: gitrun::Ran| match ran {
        Ok(out) if out.ok() => Ok(out.stdout),
        Ok(out) => Err(out
            .stderr
            .lines()
            .last()
            .unwrap_or("git failed")
            .replace(token_or(token), "***")),
        Err(fault) => Err(fault.to_string()),
    };
    said(gitrun::git(private, &env, &["init", "--quiet"], LOCAL_S).await)?;
    let one = [
        "fetch",
        "--quiet",
        "--depth=1",
        "--no-tags",
        "--no-recurse-submodules",
        url,
        revision,
    ];
    said(gitrun::git(private, &signed_in, &one, FETCH_S).await)?;
    let there = ["checkout", "--quiet", "--detach", revision];
    said(gitrun::git(private, &env, &there, LOCAL_S).await)?;
    let head = said(gitrun::git(private, &env, &["rev-parse", "HEAD"], LOCAL_S).await)?;
    if !head.trim().eq_ignore_ascii_case(revision) {
        return Err("GitHub gave another commit".into());
    }
    std::fs::remove_file(private.join(".git/FETCH_HEAD")).map_err(|e| e.to_string())
}

/// What an error text must not repeat: the token, or a string no text holds.
fn token_or(token: &str) -> &str {
    if token.is_empty() {
        "\0"
    } else {
        token
    }
}

/// Copy `private` to `folder/new` as the job's user, so the files are its own.
async fn hand_over(private: &Path, folder: &Path, user: Option<&JobUser>) -> Result<(), String> {
    let text = |e: std::io::Error| e.to_string();
    let mut from = tokio::process::Command::new("tar")
        .args(["-cf", "-", "-C"])
        .arg(private)
        .arg(".")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(text)?;
    let files: Stdio = from
        .stdout
        .take()
        .expect("piped stdout")
        .try_into()
        .map_err(text)?;
    let into = crate::job_user::command(user, "/bin/sh")
        .args(["-c", &crate::job_user::making(user, TAKE), "sh"])
        .arg(folder)
        .stdin(files)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .status();
    let (read, written) = tokio::join!(from.wait(), into);
    match (
        read.map_err(text)?.success(),
        written.map_err(text)?.success(),
    ) {
        (true, true) => Ok(()),
        _ => Err("its files could not be copied".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn a_checkout_is_one_commit_with_no_remote_no_other_branch_and_no_token() {
        let dir = std::env::temp_dir().join(format!("repo-{}", uuid::Uuid::new_v4().simple()));
        let source = dir.join("source");
        std::fs::create_dir_all(&source).unwrap();
        let git = |args: &[&str]| {
            let out = std::process::Command::new("git")
                .arg("-C")
                .arg(&source)
                .args(["-c", "user.name=Acme", "-c", "user.email=dev@acme.example"])
                .args(args)
                .output()
                .unwrap();
            assert!(
                out.status.success(),
                "{}",
                String::from_utf8_lossy(&out.stderr)
            );
            String::from_utf8(out.stdout).unwrap().trim().to_string()
        };
        git(&["init", "--quiet", "--initial-branch=main"]);
        std::fs::write(source.join("app.txt"), "asked for").unwrap();
        git(&["add", "."]);
        git(&["commit", "--quiet", "-m", "one"]);
        let wanted = git(&["rev-parse", "HEAD"]);
        git(&["branch", "secret-plan"]);
        std::fs::write(source.join("app.txt"), "later").unwrap();
        git(&["commit", "--quiet", "-am", "two"]);

        let (private, folder) = (dir.join("private"), dir.join("job"));
        let url = source.display().to_string();
        fetch(&url, "SYNTH_REPO_TOKEN", &wanted, &private)
            .await
            .unwrap();
        hand_over(&private, &folder, None).await.unwrap();
        let new = folder.join("new");
        assert_eq!(
            std::fs::read_to_string(new.join("app.txt")).unwrap(),
            "asked for"
        );
        assert_eq!(
            std::fs::read_to_string(new.join(".git/HEAD"))
                .unwrap()
                .trim(),
            wanted
        );
        let mut look = vec![new.clone()];
        while let Some(at) = look.pop() {
            for entry in std::fs::read_dir(at).unwrap().flatten() {
                let path = entry.path();
                if path.is_dir() {
                    look.push(path);
                    continue;
                }
                let bytes = String::from_utf8_lossy(&std::fs::read(&path).unwrap()).into_owned();
                for never in ["SYNTH_REPO_TOKEN", "secret-plan", "[remote", url.as_str()] {
                    assert!(!bytes.contains(never), "{never} in {}", path.display());
                }
            }
        }
        // A commit the source does not have is no checkout, and a name is never read as an option or a path.
        assert!(fetch(&url, "", &"0".repeat(40), &private).await.is_err());
        assert!(is_name("acme/app.js") && is_commit(&wanted));
        for bad in [
            "acme",
            "--upload-pack=x/y",
            "acme/../x",
            "acme/a b",
            "../x/y",
        ] {
            assert!(!is_name(bad), "{bad}");
        }
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
