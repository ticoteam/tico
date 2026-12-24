//! A bot's own repository onto the computer it is assigned to (service.py fetch_repository, github_access and
//! git_credentials.clone_repository / empty_clone / discard_partial): a bot placed on or moved to a computer that
//! has never held it has no checkout, and nothing else puts one there. A failure is remembered for FETCH_RETRY_S,
//! so every heartbeat is not a clone, and its cause is the bot's readiness problem. A checkout that exists only
//! here gets its GitHub home at readiness time too, not only on a turn (service.py publish_unpublished).

use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::env::Env;
use crate::gitrun::{self, Fault};
use crate::runner::Runner;
use crate::util::{log, text_of, truthy};

pub const FETCH_RETRY_S: u64 = 120;
/// How long a heartbeat waits for missing repositories (`fetch_missing`): most are here by then, and its rows say so.
pub const FETCH_WAIT: Duration = Duration::from_secs(20);
/// How many missing repositories are fetched at once, so a slow one does not hold up the rest.
const FETCHES: usize = 3;
/// How a readiness row says its repository is on its way: the server's Health reads it (backend/health_github.py).
const DOWNLOADING: &str = "is being downloaded to this computer";

/// The bots whose missing repository is being fetched.
pub type Fetches = Arc<std::sync::Mutex<std::collections::HashSet<String>>>;

/// One bot's fetch, in `Fetches` until it is dropped.
struct Fetching(Fetches, String);

impl Fetching {
    /// None while an earlier fetch of the bot goes on.
    fn begin(fetches: &Fetches, bot: &str) -> Option<Fetching> {
        let new = fetches.lock().unwrap().insert(bot.to_string());
        new.then(|| Fetching(fetches.clone(), bot.to_string()))
    }
}

impl Drop for Fetching {
    fn drop(&mut self) {
        self.0.lock().unwrap().remove(&self.1);
    }
}
/// How long a checkout whose history GitHub has not taken is left before the next readiness-time try.
const PUBLISH_RETRY: Duration = Duration::from_secs(3600);
/// One readiness-time publish every this long across all bots, so many unpublished checkouts spread their calls out.
const PUBLISH_SPACING: Duration = Duration::from_secs(20);

/// When each bot's history was last offered to GitHub at readiness, and when the next one may go.
static PUBLISHED: std::sync::Mutex<
    Option<(std::collections::HashMap<String, Instant>, Option<Instant>)>,
> = std::sync::Mutex::new(None);

/// Whether `bot` is due a readiness-time publish now; notes it as tried when it is.
fn publish_due(bot: &str, now: Instant) -> bool {
    let mut guard = PUBLISHED.lock().unwrap();
    let (checked, next) = guard.get_or_insert_with(Default::default);
    if checked
        .get(bot)
        .is_some_and(|at| now.duration_since(*at) < PUBLISH_RETRY)
        || next.is_some_and(|n| now < n)
    {
        return false;
    }
    checked.insert(bot.to_string(), now);
    *next = Some(now + PUBLISH_SPACING);
    true
}

type Note = (String, Instant, String);
static NOTES: std::sync::Mutex<Option<std::collections::HashMap<String, Note>>> =
    std::sync::Mutex::new(None);

fn note(bot: &str) -> Option<Note> {
    NOTES
        .lock()
        .unwrap()
        .as_ref()
        .and_then(|m| m.get(bot).cloned())
}

/// The last fetch's problem for a bot still without its checkout, for its readiness row.
pub fn problem(bot: &str) -> Option<String> {
    note(bot).map(|n| n.2).filter(|p| !p.is_empty())
}

fn remember(bot: &str, key: String, problem: String) {
    NOTES
        .lock()
        .unwrap()
        .get_or_insert_with(Default::default)
        .insert(bot.to_string(), (key, Instant::now(), problem));
}

/// Remove what a failed clone left in a folder that did not exist before it: otherwise every later try finds a
/// folder that "already exists and is not empty" and the checkout never arrives.
pub fn discard_partial(path: &Path, fresh: bool) {
    if fresh
        && path.is_dir()
        && !path
            .symlink_metadata()
            .is_ok_and(|m| m.file_type().is_symlink())
    {
        let _ = std::fs::remove_dir_all(path);
    }
}

fn empty_dir(path: &Path) -> bool {
    std::fs::read_dir(path)
        .map(|mut d| d.next().is_none())
        .unwrap_or(false)
}

/// Whether `path` holds only a clone of a repository with no commits: what `git clone` leaves (and calls a
/// success) when GitHub's repository is still empty.
pub async fn empty_clone(path: &Path) -> bool {
    if !path.join(".git").is_dir() {
        return false;
    }
    let Ok(entries) = std::fs::read_dir(path) else {
        return false;
    };
    if entries.flatten().any(|e| e.file_name() != ".git") {
        return false;
    }
    let env = crate::safegit::clean_environment(&crate::env::process_environment());
    let (Ok(head), Ok(refs)) = (
        gitrun::git(
            path,
            &env,
            &["rev-parse", "--verify", "--quiet", "HEAD"],
            10,
        )
        .await,
        gitrun::git(path, &env, &["for-each-ref", "--count=1"], 10).await,
    ) else {
        return false;
    };
    !head.ok() && refs.ok() && refs.stdout.trim().is_empty()
}

/// `git clone` of `url` to `path`, a missing or empty folder. It is made beside `path` (`.<name>.part`) and given its
/// name once whole: the heartbeat goes on meanwhile, and never finds a half-written checkout that looks ready.
pub async fn clone_whole(path: &Path, url: &str, env: &Env) -> gitrun::Ran {
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    let part = path.with_file_name(format!(".{name}.part"));
    discard_partial(&part, true); // a clone the runner's restart cut off
    let target = part.display().to_string();
    let args = ["clone", "--quiet", url, &target];
    let done = gitrun::bare_as_bot(env, &args, crate::repositories::CLONE_TIMEOUT).await;
    if !matches!(&done, Ok(out) if out.ok()) {
        discard_partial(&part, true);
        return done;
    }
    if let Err(e) = std::fs::rename(&part, path) {
        discard_partial(&part, true);
        return Err(Fault::Io(e.to_string()));
    }
    done
}

/// (state, detail): `cloned`, or `failed` and why. Only a missing or empty folder is cloned into.
pub async fn clone_repository(
    path: &Path,
    repository: &str,
    env: &Env,
    url: Option<&str>,
) -> (&'static str, String) {
    if let Err(problem) = crate::repo_safety::outside_installation(path) {
        return ("failed", problem);
    }
    if path.exists() && (!path.is_dir() || !empty_dir(path)) {
        return (
            "failed",
            format!(
                "{} already exists here and is not an empty folder; left as it is",
                path.file_name().unwrap_or_default().to_string_lossy()
            ),
        );
    }
    let fresh = !path.exists() || empty_dir(path);
    let env = crate::safegit::environment(env);
    let wanted = url
        .map(str::to_string)
        .unwrap_or_else(|| format!("https://github.com/{repository}.git"));
    let done = match clone_whole(path, &wanted, &env).await {
        Ok(o) => o,
        Err(Fault::Timeout(t)) => {
            return ("failed", format!("git clone timed out after {t} seconds; a large repository or a slow network needs longer"));
        }
        Err(Fault::Stopped) => return ("failed", gitrun::STOPPED.into()),
        Err(Fault::Io(_)) => return ("failed", "OSError".into()),
    };
    if done.ok() {
        if empty_clone(path).await {
            discard_partial(path, fresh);
            return ("failed", format!("GitHub's {repository} is empty: the computer that built the bot has not published its history yet; it is cloned once it has"));
        }
        return ("cloned", String::new());
    }
    let stderr = if done.stderr.trim().is_empty() {
        &done.stdout
    } else {
        &done.stderr
    };
    let text = Some(crate::redact::git_failure(
        stderr,
        &crate::redact::env_secrets(&env),
        240,
    ))
    .filter(|t| !t.is_empty())
    .unwrap_or_else(|| format!("exit {}", done.code));
    if ["uthentication", "403", "Permission to", "denied to"]
        .iter()
        .any(|w| text.contains(w))
    {
        return ("failed", format!("GitHub refused the bot's token: {text}"));
    }
    if text.to_lowercase().contains("not found") {
        return (
            "failed",
            format!("GitHub has no repository {repository} that this token can see: {text}"),
        );
    }
    ("failed", text)
}

/// Fast-forwards a checkout that has lost its AGENT.md to GitHub's tip, when that tip has the file and the local
/// HEAD is an ancestor of it. Never resets, never drops a local commit, never removes the folder. "" when the file
/// is there afterwards, else why the checkout was left as it is.
/// The heal without the checkout lock, for tests; the readiness check uses heal_free_checkout.
#[cfg(test)]
pub async fn heal_checkout(path: &Path, env: &Env) -> String {
    if crate::instructions::present(&path) {
        return String::new();
    }
    let env = crate::safegit::environment(env);
    if let Err(why) = fetch_origin(path, &env).await {
        return why;
    }
    finish_heal(path, &env).await
}

/// heal_checkout for the runner's readiness check. The fetch (up to 120 s) runs without the bot's checkout lock, so
/// a turn is never queued behind it. Then the lock is taken, and the conditions are rechecked against the fetched
/// upstream before anything is merged. A busy checkout is skipped. The readiness check calls heal_or_replace.
#[cfg(test)]
pub async fn heal_free_checkout(
    lanes: &crate::sessions::Lanes,
    bot: &str,
    path: &Path,
    env: &Env,
) -> String {
    heal_or_replace(lanes, bot, path, env, "", None).await
}

/// heal_free_checkout, then, when the fast-forward cannot bring the file back (no upstream, local commits, a
/// refused merge, an upstream branch without it), replace_checkout from `repository` (`url` overrides GitHub's
/// address, for tests). No replacement when GitHub cannot be fetched (a clone would fail the same way) or when
/// `repository` is empty. "" when the checkout has its instructions file afterwards, else why it has not.
pub async fn heal_or_replace(
    lanes: &crate::sessions::Lanes,
    bot: &str,
    path: &Path,
    env: &Env,
    repository: &str,
    url: Option<&str>,
) -> String {
    if crate::instructions::present(&path) {
        return String::new();
    }
    let busy = || "its checkout is busy with a turn; it is healed at a later check".to_string();
    // A busy checkout costs no fetch this tick.
    if lanes.try_checkout(bot).is_none() {
        return busy();
    }
    let safe = crate::safegit::environment(env);
    if let Err(why) = fetch_origin(path, &safe).await {
        return why;
    }
    let Some(_checkout) = lanes.try_checkout(bot) else {
        return busy();
    };
    let why = finish_heal(path, &safe).await;
    if why.is_empty() || repository.is_empty() {
        return why;
    }
    match replace_checkout(path, repository, env, url).await {
        Ok(aside) => {
            log(&format!(
                "Tico runner: {bot}'s checkout at {} could not fast-forward ({why}); cloned {repository} again and kept the old copy at {}",
                path.display(),
                aside.display()
            ));
            String::new()
        }
        Err(more) => format!("{why}; {more}"),
    }
}

/// A checkout with no instructions file that cannot fast-forward: clone `repository` fresh beside it, and only when
/// that clone has the file, rename the old checkout aside (`<name>.set-aside-<unix seconds>`, nothing in it is
/// deleted) and put the clone in its place. A checkout with live task worktrees is never replaced: a task turn only
/// reuses a worktree of the bot's current checkout (sessions::ensure), so their branches and unpushed work would
/// be cut off from the task. The set-aside folder, or why the checkout was left as it is.
pub async fn replace_checkout(
    path: &Path,
    repository: &str,
    env: &Env,
    url: Option<&str>,
) -> Result<std::path::PathBuf, String> {
    if path
        .symlink_metadata()
        .map_or(true, |m| m.file_type().is_symlink() || !m.is_dir())
    {
        return Err("it is not a plain folder, so it is not replaced".into());
    }
    let linked = linked_worktrees(path);
    if !linked.is_empty() {
        let list: Vec<String> = linked.iter().map(|p| p.display().to_string()).collect();
        return Err(format!(
            "it has task worktrees ({}), so it is not replaced: finish or remove those tasks' worktrees first",
            list.join(", ")
        ));
    }
    // Work of a session worktree that made room, put back by the next turn on its task (sessions::ensure).
    let safe = crate::safegit::environment(env);
    let saved = [
        "for-each-ref",
        "refs/tico/session-wip",
        "refs/tico/session-recovery",
    ];
    let kept = gitrun::git_as_bot(path, &safe, &saved, 15).await;
    if !kept.is_ok_and(|o| o.ok() && o.stdout.trim().is_empty()) {
        return Err("it may hold saved work of a task, so it is not replaced".into());
    }
    let (Some(parent), Some(name)) = (path.parent(), path.file_name()) else {
        return Err("it has no parent folder to clone beside".into());
    };
    let name = name.to_string_lossy();
    let stamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs());
    let fresh = parent.join(format!(".{name}.fresh-{stamp}"));
    let mut aside = parent.join(format!("{name}.set-aside-{stamp}"));
    let mut n = 1;
    while aside.symlink_metadata().is_ok() {
        aside = parent.join(format!("{name}.set-aside-{stamp}-{n}"));
        n += 1;
    }
    if fresh.symlink_metadata().is_ok() {
        return Err(format!(
            "{} is in the way of a fresh clone; left as it is",
            fresh.display()
        ));
    }
    match clone_repository(&fresh, repository, env, url).await {
        ("cloned", _) => {}
        (_, detail) => {
            discard_partial(&fresh, true);
            return Err(format!("a fresh clone of {repository} failed: {detail}"));
        }
    }
    if !crate::instructions::present(&fresh) {
        discard_partial(&fresh, true);
        return Err(format!(
            "a fresh clone of {repository} has no AGENTS.md either"
        ));
    }
    if let Err(e) = std::fs::rename(path, &aside) {
        discard_partial(&fresh, true);
        return Err(format!("could not set the old checkout aside: {e}"));
    }
    if let Err(e) = std::fs::rename(&fresh, path) {
        let _ = std::fs::rename(&aside, path);
        discard_partial(&fresh, true);
        return Err(format!("could not put the fresh clone in place: {e}"));
    }
    Ok(aside)
}

/// The folders of `checkout`'s linked worktrees that still exist (`.git/worktrees/<name>/gitdir` names each one's
/// `.git` file). A registration whose folder is gone holds no work and does not count.
fn linked_worktrees(checkout: &Path) -> Vec<std::path::PathBuf> {
    let Ok(entries) = std::fs::read_dir(checkout.join(".git").join("worktrees")) else {
        return Vec::new();
    };
    let mut out: Vec<std::path::PathBuf> = entries
        .flatten()
        .filter_map(|e| {
            // An absolute gitdir wins in join; a relative one (worktree.useRelativePaths) is from the admin folder.
            let admin = e.path();
            std::fs::read_to_string(admin.join("gitdir"))
                .ok()
                .map(|g| admin.join(g.trim()))
        })
        .filter(|g| g.symlink_metadata().is_ok())
        .map(|g| g.parent().map_or(g.clone(), Path::to_path_buf))
        .collect();
    out.sort();
    out
}

/// The heal's fetch, run outside the repository's command gate (gitrun::fetch_ungated_as_bot) for the reason given there.
async fn fetch_origin(path: &Path, env: &Env) -> Result<(), String> {
    let fetched = gitrun::fetch_ungated_as_bot(path, env, &["fetch", "--quiet", "--no-tags"], 120)
        .await
        .map_err(|f| fault_text(&f))?;
    if !fetched.ok() {
        return Err(format!("fetch failed: {}", failure_text(&fetched, env)));
    }
    Ok(())
}

/// The locked part of a heal, against the upstream as it is now: "" when AGENT.md is there afterwards.
async fn finish_heal(path: &Path, env: &Env) -> String {
    if crate::instructions::present(&path) {
        return String::new();
    }
    match fast_forward(path, env).await {
        Ok(()) if crate::instructions::present(&path) => String::new(),
        Ok(()) => "fast-forwarded, but still has no AGENTS.md".into(),
        Err(why) => why,
    }
}

async fn fast_forward(path: &Path, env: &Env) -> Result<(), String> {
    let tip = gitrun::git_as_bot(path, env, &["rev-parse", "--verify", "--quiet", "@{u}"], 15)
        .await
        .map_err(|f| fault_text(&f))?;
    if !tip.ok() {
        return Err("it has no upstream branch to fast-forward from".into());
    }
    let tip = tip.stdout.trim().to_string();
    let mut has_file = false;
    for name in [crate::instructions::FILE, crate::instructions::OLD] {
        let found =
            gitrun::git_as_bot(path, env, &["cat-file", "-e", &format!("{tip}:{name}")], 15)
                .await
                .map_err(|f| fault_text(&f))?;
        if found.ok() {
            has_file = true;
            break;
        }
    }
    if !has_file {
        return Err("GitHub's branch has no AGENTS.md either".into());
    }
    let ancestor = gitrun::git_as_bot(
        path,
        env,
        &["merge-base", "--is-ancestor", "HEAD", &tip],
        15,
    )
    .await
    .map_err(|f| fault_text(&f))?;
    if !ancestor.ok() {
        return Err("it has local commits GitHub does not have, so it cannot fast-forward".into());
    }
    // Ignored local files are never overwritten: a file the bot ignores and holds work in is refused, not replaced.
    let merged = gitrun::git_as_bot(
        path,
        env,
        &[
            "merge",
            "--ff-only",
            "--quiet",
            "--no-overwrite-ignore",
            &tip,
        ],
        120,
    )
    .await
    .map_err(|f| fault_text(&f))?;
    if !merged.ok() {
        return Err(format!(
            "fast-forward refused: {}",
            failure_text(&merged, env)
        ));
    }
    Ok(())
}

fn fault_text(fault: &Fault) -> String {
    match fault {
        Fault::Timeout(t) => format!("git timed out after {t} seconds"),
        Fault::Stopped => gitrun::STOPPED.into(),
        Fault::Io(e) => e.clone(),
    }
}

fn failure_text(out: &gitrun::Out, env: &Env) -> String {
    let text = crate::redact::git_failure(&out.stderr, &crate::redact::env_secrets(env), 240);
    if text.is_empty() {
        format!("exit {}", out.code)
    } else {
        text
    }
}

impl Runner {
    /// (environment, problem) for talking to this bot's GitHub repository: the bot's scoped token, or the
    /// machine's own git access when no GitHub App is connected.
    pub async fn github_access(&self, bot: &str, entry: &Value) -> Result<Env, String> {
        let burst = entry["burst_preparation"].is_string();
        let response =
            if burst {
                self.client
                .post("github/token", &serde_json::json!({
                    "bot": bot, "repository": entry["repository"], "purpose": "burst_checkout",
                }), None)
                .await
            } else {
                self.tokens.git(&self.client, bot).await
            };
        let granted = match response {
            Ok(g) => g,
            Err(e) => {
                return Err(
                    crate::gitcred::token_problem(&e, &text_of(&entry["repository"]))
                        .chars()
                        .take(400)
                        .collect(),
                )
            }
        };
        let mut env = crate::env::process_environment();
        let token = text_of(&granted["token"]);
        if burst && token.is_empty() {
            return Err("No read token for this Burst checkout".into());
        }
        if truthy(granted.get("configured")) && !token.is_empty() {
            env.extend(crate::repositories::token_env(&token));
            let repository = text_of(&granted["repository"]);
            if !repository.is_empty() {
                env.insert(crate::gitcred::REPOSITORY_KEY.into(), repository);
            }
        }
        Ok(env)
    }

    /// Clone the bot's repository when it is assigned here and has no checkout. The readiness problem to show,
    /// or "" when the checkout is now here (or an independent bot has no link).
    pub async fn fetch_repository(&self, bot: &str, entry: &Value, path: &Path) -> String {
        let mut repository = text_of(&entry["repository"]);
        let config = &entry["config"];
        let personal = repository.is_empty() && truthy(config.get("shared_from"));
        if personal {
            repository = Some(crate::sessions::shared_repository_url(config))
                .filter(|u| !u.is_empty())
                .unwrap_or_else(|| text_of(&config["repo"]));
        }
        if repository.is_empty() && !personal {
            return String::new();
        }
        let key = format!(
            "{repository}\u{0}{}\u{0}{}",
            path.display(),
            entry["generation"]
        );
        // The retry window's answer comes first: the repository-identity checks below run git on every call.
        let last = note(bot);
        if let Some((k, at, problem)) = &last {
            if *k == key && at.elapsed() < Duration::from_secs(FETCH_RETRY_S) {
                return problem.clone();
            }
        }
        if let Err(problem) = crate::repo_safety::outside_installation(path) {
            return problem;
        }
        if path.join(".git").exists() && empty_clone(path).await {
            discard_partial(path, true); // an older runner's clone of the still-empty repository
        }
        // What its readiness row says meanwhile. No key matches it, so a fetch cut off here is tried again at once.
        // One that failed before keeps saying why, or a repository that never arrives would look fine.
        if !last
            .as_ref()
            .is_some_and(|(k, _, p)| *k == key && !p.is_empty())
        {
            remember(
                bot,
                String::new(),
                format!("Its repository {repository} {DOWNLOADING}"),
            );
        }
        static ROOM: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(FETCHES);
        let _room = ROOM.acquire().await;
        let mut problem = if path.join(".git").exists() {
            // A personal copy of a shared bot is cloned from its original's address: it only fast-forwards.
            let source = if personal { "" } else { repository.as_str() };
            let healed = match self.github_access(bot, entry).await {
                Ok(env) => heal_or_replace(&self.lanes, bot, path, &env, source, None).await,
                Err(why) => why,
            };
            if healed.is_empty() {
                log(&format!(
                    "Tico runner: {bot}'s checkout at {} got its AGENTS.md back from GitHub",
                    path.display()
                ));
                String::new()
            } else {
                format!("{repository} is checked out here but has no AGENTS.md: {healed}")
            }
        } else if personal {
            let detail =
                crate::sessions::clone_shared(path, config, &crate::env::process_environment())
                    .await;
            if detail.is_empty() {
                log(&format!(
                    "Tico runner: {bot} cloned from {repository} to {}",
                    path.display()
                ));
                if crate::instructions::present(&path) {
                    String::new()
                } else {
                    format!("{repository} was cloned but has no AGENTS.md")
                }
            } else {
                let named = if repository.is_empty() {
                    text_of(&config["shared_from"])
                } else {
                    repository.clone()
                };
                format!("Could not clone the original repository {named}: {detail}")
            }
        } else {
            match self.github_access(bot, entry).await {
                Ok(env) => match clone_repository(path, &repository, &env, None).await {
                    ("cloned", _) => {
                        log(&format!(
                            "Tico runner: {bot} cloned from {repository} to {}",
                            path.display()
                        ));
                        self.publish_notes.lock().unwrap().remove(bot);
                        if crate::instructions::present(&path) {
                            String::new()
                        } else {
                            format!("{repository} was cloned but has no AGENTS.md")
                        }
                    }
                    (_, detail) => format!("Could not clone {repository}: {detail}"),
                },
                Err(why) => format!("Cannot fetch {repository} onto this computer: {why}"),
            }
        };
        problem = problem.chars().take(500).collect();
        if !problem.is_empty() && last.as_ref().is_none_or(|(_, _, p)| *p != problem) {
            log(&format!("Tico runner: {bot}: {problem}"));
        }
        remember(bot, key, problem.clone());
        problem
    }

    /// Give each checkout here with no upstream its GitHub home before anyone moves the bot: one that exists only
    /// here cannot be cloned by the computer that takes it over (service.py publish_unpublished). A checkout that
    /// shares no history with GitHub's is not ready: a turn there would work without the bot's memory.
    pub async fn publish_unpublished(
        &self,
        assignments: &[Value],
        checks: &mut [serde_json::Map<String, Value>],
    ) {
        let mine = self.config.runner_id();
        for row in checks
            .iter_mut()
            .filter(|r| r.get("published") == Some(&Value::Bool(false)))
        {
            let bot = text_of(&row["bot"]);
            let Some(entry) = assignments.iter().find(|e| text_of(&e["bot"]) == bot) else {
                continue;
            };
            let repository = text_of(&entry["repository"]);
            let state = Some(text_of(&entry["state"]))
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "active".into());
            let here = !mine.is_empty() && text_of(&entry["runner_id"]) == mine;
            // A borrowed Burst checkout is published only by its own turn: recovery can hold unscanned commits.
            if here
                && entry["burst_guest"] != true
                && !repository.is_empty()
                && state == "active"
                && publish_due(&bot, Instant::now())
            {
                match self.github_access(&bot, entry).await {
                    Err(why) => {
                        self.publish_notes.lock().unwrap().insert(
                            bot.clone(),
                            format!("{repository}: {why}").chars().take(300).collect(),
                        );
                    }
                    // Without a GitHub App the machine's own git access is the person's: nothing is pushed for them.
                    Ok(env) if env.contains_key(crate::gitcred::REPOSITORY_KEY) => {
                        self.publish(&bot, Path::new(&text_of(&row["repository"])), &env)
                            .await;
                    }
                    Ok(_) => {}
                }
            }
            let unrelated = self
                .publish_notes
                .lock()
                .unwrap()
                .get(&bot)
                .cloned()
                .unwrap_or_default();
            if unrelated.contains("unrelated history") {
                let path = text_of(&row["repository"]);
                if let Some(problems) = row.get_mut("problems").and_then(|p| p.as_array_mut()) {
                    problems.push(Value::String(format!(
                        "This computer's copy of {bot} shares no history with GitHub ({unrelated}). Rename or move {path} out of the workspace \
                         (nothing in it is deleted); the runner then clones the bot from GitHub, and anything wanted from the old copy can be copied back by hand"
                    )));
                }
                row.insert("ready".into(), Value::Bool(false));
            }
        }
    }

    /// Before readiness: each bot assigned here without AGENT.md gets its repository fetched; the problem found
    /// goes to its readiness row (`problem`) in place of the plain "missing" line. The heartbeat waits at most `wait`
    /// for them, since one repository can take minutes and a computer that says nothing for that long looks offline:
    /// what is left goes on beside it, and each asks for a heartbeat when it is done.
    pub async fn fetch_missing(self: &Arc<Self>, assignments: &[Value], wait: Duration) {
        let mine = self.config.runner_id();
        let began = Instant::now();
        let mut fetches = tokio::task::JoinSet::new();
        for entry in assignments {
            let bot = text_of(&entry["bot"]);
            if mine.is_empty() || text_of(&entry["runner_id"]) != mine {
                continue;
            }
            let path = crate::sessions::local_path(&self.config, &bot, &entry["config"]);
            if crate::instructions::present(&path) {
                continue;
            }
            let Some(fetching) = Fetching::begin(&self.fetching, &bot) else {
                continue;
            };
            let (runner, entry) = (self.clone(), entry.clone());
            fetches.spawn(async move {
                runner.fetch_repository(&bot, &entry, &path).await;
                drop(fetching);
                if began.elapsed() >= wait {
                    runner.events.ask(&["heartbeat"]);
                }
            });
        }
        let all = async { while fetches.join_next().await.is_some() {} };
        if tokio::time::timeout(wait, all).await.is_err() {
            fetches.detach_all();
        }
    }
}
