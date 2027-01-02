//! Git outside the model in a turn's checkouts: the fast-forward before a turn, the push after it, and a bot's
//! first publish of its local history to GitHub.

use std::collections::BTreeMap;
use std::path::Path;
use std::time::Instant;

use crate::env::Env;
use crate::redact;

/// The environment git runs with outside the model: process settings and the turn's GitHub helper settings
/// only (runner_support/safe_git.py environment).
pub(super) fn git_env(turn: &Env) -> Env {
    crate::safegit::environment(turn)
}

/// Runner git in a checkout: no hooks, no fsmonitor, no optional locks (safe_git.prefix).
pub(super) async fn git(
    path: &Path,
    env: &Env,
    args: &[&str],
    timeout_s: u64,
) -> Option<(bool, String, String)> {
    let out = crate::gitrun::git_as_bot(path, env, args, timeout_s)
        .await
        .ok()?;
    Some((out.ok(), out.stdout, out.stderr))
}

/// Why git failed, scrubbed of the turn's tokens and anything shaped like a credential before it is cut.
fn git_reason(stderr: &str, env: &Env) -> String {
    let text = redact::git_failure(stderr, &redact::env_secrets(env), 200);
    if text.is_empty() {
        "git failed".into()
    } else {
        text
    }
}

/// Fast-forward a clean checkout to its upstream before the turn (service.py pull_repo). "" when fine.
pub async fn pull_repo(path: &Path, env: &Env) -> String {
    if let Err(problem) = crate::repo_safety::outside_installation(path) {
        return problem;
    }
    if !path.join(".git").exists() {
        return String::new();
    }
    let env = git_env(env);
    match git(path, &env, &["status", "--porcelain"], 15).await {
        Some((true, out, _)) if out.trim().is_empty() => {}
        Some(_) => return String::new(),
        None => return "timed out".into(),
    }
    // A turn's second refresh of this repository and upstream merges what its first fetch brought, and a chat turn
    // merges what the runner's fetch from moments ago brought, then fetches again in the background (crate::fetch_fresh).
    let upstream = crate::fetch_fresh::upstream(path, &env).await;
    let fresh = upstream.as_ref().is_some_and(|u| u.fresh());
    let mut behind = None;
    if let Some(u) = upstream.as_ref().filter(|u| !fresh && u.recent()) {
        if u.take_behind(path, &env).await {
            behind = Some(u);
        }
    }
    if let Some(u) = behind {
        crate::util::mark("fetch_skipped", u.turn());
    } else if !fresh {
        let began = Instant::now();
        match git(path, &env, &["fetch", "--quiet", "--no-tags"], 45).await {
            Some((true, _, _)) => {
                if let Some(u) = &upstream {
                    u.fetched(began);
                    if u.chat() {
                        crate::util::mark("fetched_first", u.turn());
                    }
                }
            }
            Some((false, _, err)) => return git_reason(&err, &env),
            None => return "timed out".into(),
        }
    }
    let merged = match git(path, &env, &["merge", "--ff-only", "--quiet", "@{u}"], 45).await {
        Some((true, _, _)) => String::new(),
        Some((false, _, err)) => {
            let lower = err.to_lowercase();
            if lower.contains("no upstream")
                || lower.contains("no merge")
                || lower.contains("unknown revision")
            {
                String::new()
            } else {
                git_reason(&err, &env)
            }
        }
        None => "timed out".into(),
    };
    // After the fast-forward, so the turn's tree is settled before anything fetches beside it.
    if let Some(u) = behind {
        u.refresh_behind(path, &env);
    }
    merged
}

/// Why nothing of a checkout may be pushed (`redact::held_back`).
async fn held_back(path: &Path) -> Option<&'static str> {
    let root = path.to_path_buf();
    crate::util::off_worker(move || redact::held_back(&root, "HEAD", &[])).await
}

/// Push the turn's commits to the checkout's upstream (service.py push_repo): never forces or pulls; a
/// checkout without an upstream, or not ahead of it, is left alone. A push refused as behind comes back as
/// `non-fast-forward`, which sessions.rs push_checkout catches up and pushes again.
pub async fn push_repo(path: &Path, env: &Env) -> (i64, String) {
    if !path.join(".git").exists() {
        return (0, String::new());
    }
    let env = git_env(env);
    let ahead = match git(path, &env, &["rev-list", "--count", "@{u}..HEAD"], 10).await {
        Some((true, out, _)) => out.trim().parse::<i64>().unwrap_or(0),
        _ => 0,
    };
    if ahead == 0 {
        return (0, String::new());
    }
    if let Some(why) = held_back(path).await {
        return (ahead, why.into());
    }
    let branch = git(path, &env, &["symbolic-ref", "-q", "HEAD"], 10)
        .await
        .map(|(_, o, _)| o.trim().to_string())
        .unwrap_or_default();
    let mut target = String::new();
    if !branch.is_empty() {
        let format = "--format=%(upstream:remotename)%09%(upstream:remoteref)";
        target = git(path, &env, &["for-each-ref", format, &branch], 10)
            .await
            .map(|(_, o, _)| o)
            .unwrap_or_default();
    }
    let (remote, rref) = target
        .trim()
        .split_once('\t')
        .map(|(a, b)| (a.to_string(), b.to_string()))
        .unwrap_or_default();
    if remote == "." {
        return (
            ahead,
            format!(
                "it tracks the local branch {}, not a remote",
                rref.trim_start_matches("refs/heads/")
            ),
        );
    }
    if remote.is_empty() || rref.is_empty() {
        return (
            ahead,
            "could not identify the upstream push destination".into(),
        );
    }
    let Some((true, head, _)) = git(path, &env, &["rev-parse", "--verify", "HEAD"], 10).await
    else {
        return (ahead, "could not identify the commit to push".into());
    };
    let head = head.trim();
    if let Err(e) = crate::worktrees::require_remote_history(path, &env, &remote, head).await {
        return (ahead, e.text());
    }
    let dest = format!("{head}:{rref}");
    let began = Instant::now();
    match git(
        path,
        &env,
        &[
            "push",
            "-q",
            "--no-follow-tags",
            "--recurse-submodules=no",
            &remote,
            &dest,
        ],
        60,
    )
    .await
    {
        Some((true, _, _)) => {
            crate::fetch_fresh::note(path, &env, began).await;
            (ahead, String::new())
        }
        Some((false, _, err)) => {
            let err = err.trim();
            if !err.contains("[remote rejected]")
                && (err.contains("non-fast-forward") || err.contains("rejected"))
            {
                (ahead, "non-fast-forward".into())
            } else if err.contains("uthentication")
                || err.contains("403")
                || err.contains("Permission")
            {
                (ahead, "authentication".into())
            } else {
                (ahead, git_reason(err, &env))
            }
        }
        None => (ahead, "timed out".into()),
    }
}

/// Whether a remote URL names `owner/name` on github.com, however it is spelled (git_credentials._same_repository).
fn same_repository(url: &str, repository: &str) -> bool {
    let text = url.trim().to_lowercase();
    let text = text.strip_suffix('/').unwrap_or(&text);
    let text = text.strip_suffix(".git").unwrap_or(text);
    let repo = repository.to_lowercase();
    text.ends_with(&format!("github.com/{repo}")) || text.ends_with(&format!("github.com:{repo}"))
}

/// Give a bot's local history its first home on GitHub: a checkout with commits
/// and no upstream gets `origin` set to the bot's repository and `git push -u origin <branch>`, with the turn's own
/// scoped token. Never forces; a remote holding history this checkout lacks is left alone and reported.
/// (state, detail): `published`, `current` (nothing to do), `skipped` or `failed`.
/// Whether `publish_history` would find the checkout's history already published ("current"): a branch with commits
/// that tracks an upstream. Read without the push lock; anything else goes the whole way, under it.
pub(crate) async fn published_already(path: &Path, env: &Env) -> bool {
    if crate::repo_safety::outside_installation(path).is_err() || !path.join(".git").exists() {
        return false;
    }
    let env = git_env(env);
    // An upstream means a branch is checked out: a detached HEAD has none.
    for args in [
        &["rev-parse", "--verify", "-q", "HEAD"][..],
        &["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
    ] {
        if !matches!(git(path, &env, args, 15).await, Some((true, _, _))) {
            return false;
        }
    }
    true
}

pub async fn publish_history(path: &Path, repository: &str, env: &Env) -> (&'static str, String) {
    if let Err(problem) = crate::repo_safety::outside_installation(path) {
        return ("failed", problem);
    }
    if repository.is_empty() || !path.join(".git").exists() {
        return (
            "skipped",
            if repository.is_empty() {
                "no repository link"
            } else {
                "not a git checkout"
            }
            .into(),
        );
    }
    let env = git_env(env);
    let secrets = redact::env_secrets(&env);
    let why = |out: &str, err: &str| {
        let text =
            redact::git_failure(if err.trim().is_empty() { out } else { err }, &secrets, 200);
        if text.is_empty() {
            "git failed".to_string()
        } else {
            text
        }
    };
    macro_rules! run {
        ($args:expr) => {
            run!($args, 15)
        };
        ($args:expr, $t:expr) => {
            match git(path, &env, $args, $t).await {
                Some(r) => r,
                None => return ("failed", "timed out".into()),
            }
        };
    }
    let branch = run!(&["symbolic-ref", "--short", "-q", "HEAD"])
        .1
        .trim()
        .to_string();
    if branch.is_empty() {
        return ("skipped", "no branch is checked out".into());
    }
    if !run!(&["rev-parse", "--verify", "-q", "HEAD"]).0 {
        return ("skipped", "no commits yet".into());
    }
    if run!(&["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]).0 {
        return ("current", String::new());
    }
    if let Some(why) = held_back(path).await {
        return ("failed", why.into());
    }
    let wanted = format!("https://github.com/{repository}.git");
    let (has_origin, current, _) = run!(&["config", "--get", "remote.origin.url"]);
    let current = if has_origin {
        current.trim().to_string()
    } else {
        String::new()
    };
    if !current.is_empty() && current != wanted && !same_repository(&current, repository) {
        return (
            "failed",
            format!(
                "origin is {}, not {repository}; left as it is",
                redact::scrub_credentials(&current, &secrets)
            ),
        );
    }
    if !has_origin {
        let (ok, out, err) = run!(&["remote", "add", "origin", &wanted]);
        if !ok {
            return (
                "failed",
                format!("could not add origin: {}", why(&out, &err)),
            );
        }
    } else if current.is_empty() {
        run!(&["remote", "set-url", "origin", &wanted]);
    }
    if let Err(e) = crate::worktrees::single_remote_destination(path, &env, "origin").await {
        return ("failed", e.text());
    }
    let (ok, listed, err) = run!(&["ls-remote", "--heads", "origin"], 60);
    if !ok {
        let text = why(&listed, &err);
        return (
            "failed",
            if ["uthentication", "403", "Permission", "denied"]
                .iter()
                .any(|w| text.contains(w))
            {
                "GitHub refused the bot's token".into()
            } else {
                format!("could not reach {repository}: {text}")
            },
        );
    }
    let remote: BTreeMap<String, String> = listed
        .lines()
        .filter_map(|l| l.split_once('\t'))
        .map(|(sha, name)| {
            (
                name.trim_start_matches("refs/heads/").to_string(),
                sha.to_string(),
            )
        })
        .collect();
    if !remote.is_empty() {
        // Anything already there must be an ancestor of what is pushed, or this would rewrite it.
        let names: Vec<String> = if remote.contains_key(&branch) {
            vec![branch.clone()]
        } else {
            remote.keys().take(20).cloned().collect()
        };
        let mut fetch = vec!["fetch", "--quiet", "--no-tags", "origin"];
        fetch.extend(names.iter().map(String::as_str));
        let fetched = run!(&fetch, 60).0;
        let ancestor = fetched
            && remote.contains_key(&branch)
            && run!(&["merge-base", "--is-ancestor", &remote[&branch], "HEAD"]).0;
        if !ancestor {
            let unrelated = fetched && {
                // Only a definite answer counts: a shallow checkout or a git error is not proof.
                let shallow = run!(&["rev-parse", "--is-shallow-repository"])
                    .1
                    .trim()
                    .to_string();
                let mut codes = vec![];
                if shallow == "false" {
                    for name in &names {
                        let sha = remote[name].clone();
                        let code = crate::isolation::command("git")
                            .args(crate::safegit::args(path))
                            .args(["merge-base", &sha, "HEAD"])
                            .env_clear()
                            .envs(&env)
                            .stdin(std::process::Stdio::null())
                            .output()
                            .await
                            .ok()
                            .and_then(|o| o.status.code());
                        codes.push(code);
                    }
                }
                !codes.is_empty() && codes.iter().all(|c| *c == Some(1))
            };
            let shown = names.join(", ");
            return (
                "failed",
                if unrelated {
                    format!(
                        "{repository} holds unrelated history on {shown}{}; nothing pushed",
                        if remote.contains_key(&branch) {
                            String::new()
                        } else {
                            format!(", not {branch}")
                        }
                    )
                } else if !remote.contains_key(&branch) {
                    format!(
                        "{repository} already has history on {}, not {branch}; nothing pushed",
                        remote.keys().cloned().collect::<Vec<_>>().join(", ")
                    )
                } else {
                    format!(
                        "{repository} already has different history on {branch}; nothing pushed"
                    )
                },
            );
        }
        if let Err(e) = crate::worktrees::require_remote_history(path, &env, "origin", "HEAD").await
        {
            return ("failed", e.text());
        }
    } else if !run!(&["for-each-ref", "refs/remotes/origin/"])
        .1
        .trim()
        .is_empty()
        || run!(&["config", "--get", &format!("branch.{branch}.remote")]).0
    {
        return (
            "failed",
            "Origin has no branches but the checkout has tracked it before".into(),
        );
    }
    let (ok, out, err) = run!(
        &[
            "push",
            "-q",
            "--no-follow-tags",
            "--recurse-submodules=no",
            "-u",
            "origin",
            &branch
        ],
        60
    );
    if !ok {
        return ("failed", format!("push failed: {}", why(&out, &err)));
    }
    ("published", String::new())
}
