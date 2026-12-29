//! Full Claude logins on this computer (backend/claude_login.py): what a plan signed in with `claude auth login`
//! needs from the computers that run its turns.
//!
//! - Tokens: each running turn holds only a short-lived access token in its own `.credentials.json`
//!   (model_subscriptions.rs). When the plan was refreshed elsewhere the server hands the new one, and every home of
//!   that plan here is rewritten at once (`model_subscriptions::rewrite`).
//! - Refreshes: the server leases one refresh per plan to one computer when less than an hour is left. The refresh
//!   runs `claude auth status --json`, as the runner (never a bot's user), on a copy of the login in a folder of the
//!   lease's own in the runner's private state (`<sid>/work-<lease>`: refresh tokens are single-use, and a spent one
//!   blanks the file it is in). It keeps the outcome there as `pending-<lease>.json` (0600) before anything is cleaned
//!   up, puts the new access token in this computer's own turns at once (the old one is revoked), and sends the outcome
//!   until the server answers: the server keeps one result per lease, so a resend is harmless. Only the server's answer
//!   says which revision the turns now hold (`model_subscriptions::rewrite`), or that it kept another login (`stale`:
//!   they take the server's on the poll that follows). A workspace a crash left behind is read on the next poll: a
//!   login rotated there is kept and sent like any other.
//! - Usage: the server schedules each plan's usage read (`GET /api/oauth/usage`, what Claude Code's `/usage` reads)
//!   and hands it to one computer with the plan's access token. Only fixed states, the windows' numbers and how many
//!   reset credits the plan can use now (never a grant's id) travel back; a 429 carries its Retry-After, and nothing
//!   here ever marks the plan for Reconnect.
//!
//! Never logs a token, a login or the provider's text.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::client::ApiError;
use crate::runner::Runner;
use crate::util::text_of;

pub const CAPABILITY: &str = "claude_login_v1";
/// How often the relay asks while the event stream is down (relays.rs `wants`).
pub const POLL_S: f64 = 60.0;
/// With the plan's reset credits (`cedar_ember`), as Claude Code asks for them; no spend.
const USAGE_URL: &str = "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1";
const REFRESH_TIMEOUT: Duration = Duration::from_secs(60);
const USAGE_TIMEOUT: Duration = Duration::from_secs(20);
/// An older server without the route is asked again after this long.
const MISSING_FOR: Duration = Duration::from_secs(600);
/// A job done here is not done again for this long, whatever the server hands.
const REMEMBER: Duration = Duration::from_secs(30 * 60);
const MAX_JOBS: usize = 4;
/// The most plans one poll may report (backend/claude_login.py MAX_LIVE): more go in further polls (`bodies`).
const MAX_LIVE: usize = 50;

/// The poll's bodies for the plans held here (`live`): at most MAX_LIVE each, one even when none is held. A longer list
/// is refused (422), which reads as a server without the route and stops every refresh here for MISSING_FOR.
fn bodies(live: &[(String, i64)]) -> Vec<Value> {
    let plans: Vec<Value> = live
        .iter()
        .map(|(id, revision)| json!({"subscription": id, "revision": revision}))
        .collect();
    if plans.is_empty() {
        return vec![json!({"live": []})];
    }
    plans
        .chunks(MAX_LIVE)
        .map(|chunk| json!({"live": chunk}))
        .collect()
}

#[derive(Default)]
pub struct Logins {
    /// Leases and usage requests already answered here.
    done: HashMap<String, Instant>,
    missing: Option<Instant>,
}

impl Logins {
    /// One pass: send what is waiting on disk, then (when asked, or turns here run on a full login) ask the server
    /// for new tokens and jobs and do them.
    pub async fn poll(&mut self, runner: &Arc<Runner>, ask: bool) -> Result<(), ApiError> {
        let dir = runner.config.state_dir().join("claude-logins");
        recover(&dir);
        // An answer may name a newer login than the turns here hold: asked for now, not on the next tick.
        let answered = flush(runner, &dir).await?;
        let mut live = crate::model_subscriptions::live_logins();
        live.extend(crate::codex_plans::live());
        if !(ask || answered) || self.missing.is_some_and(|at| at.elapsed() < MISSING_FOR) {
            return Ok(());
        }
        let mut bodies = bodies(&live).into_iter();
        let first = bodies.next().unwrap_or_else(|| json!({"live": []}));
        let answer = match runner
            .client
            .post("runner-claude-logins", &first, None)
            .await
        {
            Ok(a) => a,
            Err(e) if [404, 405, 422].contains(&e.status) => {
                self.missing = Some(Instant::now());
                return Ok(());
            }
            Err(e) => return Err(e),
        };
        self.missing = None;
        self.done.retain(|_, at| at.elapsed() < REMEMBER);
        // Each answer's tokens are stored as it comes, so a host waiting on one does not wait on the next poll.
        take_tokens(&answer);
        if answer["pool_prompts"] == true || answer["inbox_rewrites"] == true {
            crate::pool_prompt::trigger(runner);
        }
        // The rest of the plans held here, for their tokens only: each answer names the same jobs, done once below.
        let mut failed = None;
        for body in bodies {
            match runner
                .client
                .post("runner-claude-logins", &body, None)
                .await
            {
                Ok(more) => take_tokens(&more),
                Err(e) => {
                    failed = Some(e);
                    break;
                }
            }
        }
        for job in answer["refreshes"]
            .as_array()
            .into_iter()
            .flatten()
            .take(MAX_JOBS)
        {
            let lease = text_of(&job["lease"]);
            if !safe(&lease)
                || self.done.contains_key(&lease)
                || pending_path(&dir, job).is_some_and(|p| p.exists())
            {
                continue; // done here already: only its upload may still be owed
            }
            // A runner on its way out starts none: its end would cut the refresh off. The lease lapses to another.
            let _running = runner.plan_refresh.lock().await;
            if runner.stop.load(std::sync::atomic::Ordering::SeqCst) {
                break;
            }
            self.done.insert(lease, Instant::now());
            refresh(&dir, job).await;
        }
        flush(runner, &dir).await?;
        for job in answer["usage"]
            .as_array()
            .into_iter()
            .flatten()
            .take(MAX_JOBS)
        {
            let id = text_of(&job["id"]);
            let sid = text_of(&job["subscription"]);
            if !safe(&id) || !safe(&sid) || self.done.contains_key(&id) {
                continue;
            }
            self.done.insert(id.clone(), Instant::now());
            let mut result = if job["provider"] == "codex" {
                codex_usage(&dir, job).await
            } else {
                let token = text_of(&job["token"]);
                let mut read = read_usage(&token).await;
                // `models`: the plan's own Claude Code models too, as its `initialize` lists them (plan_models).
                if job["models"] == true && read["state"] == "succeeded" {
                    if let Some(models) = plan_models(&sid, &token).await {
                        read["claude_models"] = json!(models);
                    }
                }
                read
            };
            // Only a server whose job asks reads it (backend/claude_login.py `UsageResult` refuses it otherwise).
            if job["scoped_model"] != true {
                if let Some(fields) = result.as_object_mut() {
                    fields.remove("scoped_model");
                }
            }
            result["id"] = json!(id);
            if let Err(e) = runner
                .client
                .post(&format!("runner-claude-logins/{sid}/usage"), &result, None)
                .await
            {
                if e.retryable {
                    return Err(e);
                }
            }
        }
        failed.map_or(Ok(()), Err)
    }
}

/// Store the new tokens one answer of the plan poll hands for the plans held here.
fn take_tokens(answer: &Value) {
    for token in answer["tokens"].as_array().into_iter().flatten() {
        let (id, value) = (text_of(&token["subscription"]), text_of(&token["value"]));
        if let Some(revision) = token["revision"].as_i64() {
            if !crate::codex_plans::rewrite(&id, revision, &value) {
                crate::model_subscriptions::rewrite(&id, revision, &value);
            }
        }
    }
}

fn safe(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 80
        && id
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

fn pending_path(dir: &Path, job: &Value) -> Option<PathBuf> {
    let (sid, lease) = (text_of(&job["subscription"]), text_of(&job["lease"]));
    (safe(&sid) && safe(&lease)).then(|| dir.join(&sid).join(format!("pending-{lease}.json")))
}

/// The lease's own workspace: the job as handed (`job.json`) and the copy `claude` refreshes (`.claude/`).
fn work_path(dir: &Path, job: &Value) -> Option<PathBuf> {
    let (sid, lease) = (text_of(&job["subscription"]), text_of(&job["lease"]));
    (safe(&sid) && safe(&lease)).then(|| dir.join(&sid).join(format!("work-{lease}")))
}

/// Write `text` 0600, whole or not at all, in the supervisor's own state.
pub(crate) fn keep(path: &Path, text: &str) -> Result<(), String> {
    use std::io::Write;
    use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
    let parent = path.parent().ok_or("no folder")?;
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(parent)
        .map_err(|e| e.to_string())?;
    let staged = path.with_extension(format!("tico-{}", uuid::Uuid::new_v4().simple()));
    let written = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&staged)
        .and_then(|mut f| f.write_all(text.as_bytes()).and_then(|_| f.sync_all()))
        .and_then(|_| std::fs::rename(&staged, path));
    if written.is_err() {
        let _ = std::fs::remove_file(&staged);
    }
    written.map_err(|e| e.to_string())
}

/// Send every refresh outcome still on disk. The server answers each lease once and the same way again after
/// (backend/claude_login.py refresh_result), so any answer about the lease, kept or not, ends it. A network failure, a
/// refusal that is not about it (a proxy's, an older server's, this computer's own sign-in) and a file that cannot be
/// read now all leave it for the next poll: it may be the only copy of the plan's login. A kept login's revision is now
/// this computer's turns' too; one not kept leaves them to take the server's. Returns whether the server answered any.
async fn flush(runner: &Runner, dir: &Path) -> Result<bool, ApiError> {
    let mut answered = false;
    for sub in std::fs::read_dir(dir).into_iter().flatten().flatten() {
        let sid = sub.file_name().to_string_lossy().to_string();
        for entry in std::fs::read_dir(sub.path())
            .into_iter()
            .flatten()
            .flatten()
        {
            let name = entry.file_name().to_string_lossy().to_string();
            if !(name.starts_with("pending-") && name.ends_with(".json")) || !safe(&sid) {
                continue;
            }
            let Ok(text) = std::fs::read(entry.path()) else {
                continue;
            };
            let Ok(body) = serde_json::from_slice::<Value>(&text) else {
                let _ = std::fs::remove_file(entry.path());
                continue;
            };
            match runner
                .client
                .post(
                    &format!("runner-claude-logins/{sid}/refreshed"),
                    &body,
                    None,
                )
                .await
            {
                Ok(answer) => {
                    answered = true;
                    acknowledged(&sid, &body, &answer);
                    let _ = std::fs::remove_file(entry.path());
                }
                Err(e) if !e.retryable && e.status != 0 && e.status != 429 && e.status < 500 => {
                    let about_it =
                        e.code != crate::client::UNNAMED && ![401, 403].contains(&e.status);
                    if body["state"] == "succeeded" && !about_it {
                        continue;
                    }
                    answered = true;
                    acknowledged(&sid, &body, &json!({"stored": false}));
                    let _ = std::fs::remove_file(entry.path());
                }
                Err(e) => return Err(e),
            }
        }
    }
    Ok(answered)
}

/// What the server's answer to a refresh means for this computer's turns on the plan.
fn acknowledged(sid: &str, sent: &Value, answer: &Value) {
    if sent["state"] != "succeeded" {
        return; // nothing was written into a turn
    }
    let file = serde_json::from_str::<Value>(&text_of(&sent["value"]))
        .ok()
        .and_then(|v| turn_file(&v));
    match (answer["stored"] == true, answer["revision"].as_i64(), file) {
        (true, Some(revision), Some(file)) => {
            crate::model_subscriptions::rewrite(sid, revision, &file);
        }
        _ => crate::model_subscriptions::stale(sid),
    }
}

/// A turn's `.credentials.json` for a login: its OAuth part without the refresh token
/// (backend/claude_login.py turn_file).
pub fn turn_file(value: &Value) -> Option<String> {
    let mut oauth = value.get("claudeAiOauth")?.as_object()?.clone();
    oauth.remove("refreshToken");
    Some(json!({"claudeAiOauth": oauth}).to_string())
}

/// What a refresh found: the new login (the old one's account kept when the CLI left none), else whether the login
/// is gone (`rejected`) or only not refreshed this time (`failed`).
pub fn refreshed(
    old: &Value,
    creds: Option<&str>,
    settings: Option<&str>,
    status: Option<&Value>,
) -> Result<Value, &'static str> {
    let creds: Option<Value> = creds.and_then(|t| serde_json::from_str(t).ok());
    let oauth = creds
        .as_ref()
        .and_then(|c| c.get("claudeAiOauth"))
        .filter(|o| o["accessToken"].is_string());
    let signed_out = status.is_some_and(|s| s["loggedIn"] == false);
    let Some(oauth) = oauth.filter(|o| o["refreshToken"].is_string()) else {
        // A spent refresh token leaves the file blank; the CLI then says it is signed out.
        return Err(if signed_out { "rejected" } else { "failed" });
    };
    let old_oauth = &old["claudeAiOauth"];
    if oauth["refreshToken"] == old_oauth["refreshToken"]
        || oauth["accessToken"] == old_oauth["accessToken"]
    {
        return Err("failed"); // nothing rotated
    }
    let account = settings
        .and_then(|t| serde_json::from_str::<Value>(t).ok())
        .and_then(|s| s.get("oauthAccount").cloned())
        .filter(|a| a["emailAddress"] == old["oauthAccount"]["emailAddress"])
        .unwrap_or_else(|| old["oauthAccount"].clone());
    Ok(json!({"claudeAiOauth": oauth, "oauthAccount": account}))
}

/// One leased refresh, in the lease's workspace: the job kept there first, then the login copied with its access
/// token marked expired so `claude auth status` refreshes it (`run_refresh`), then the outcome kept (`settle`).
async fn refresh(dir: &Path, job: &Value) {
    let (Some(pending), Some(work)) = (pending_path(dir, job), work_path(dir, job)) else {
        return;
    };
    let old = serde_json::from_str::<Value>(&text_of(&job["value"]))
        .ok()
        .unwrap_or_default();
    let outcome = if job["provider"] == "codex" {
        codex_refresh(&work, job, &old).await
    } else {
        run_refresh(&work, job, &old, REFRESH_TIMEOUT).await
    };
    settle(&work, &pending, job, outcome);
}

/// Keep a refresh's outcome as `pending-<lease>.json`, and only then remove the lease's workspace (a crash in between
/// leaves both: the pending file wins). A refreshed login goes into this computer's own turns at once.
fn settle(work: &Path, pending: &Path, job: &Value, outcome: Result<Value, &'static str>) {
    if outcome == Err(UNREAD) {
        return; // the workspace stays: `recover` reads it on a later poll
    }
    let sid = text_of(&job["subscription"]);
    let mut body = json!({"lease": job["lease"], "revision": job["revision"]});
    match &outcome {
        Ok(new) => {
            let text = new.to_string();
            let secrets = if job["provider"] == "codex" {
                crate::model_subscriptions::secrets_in(&text)
            } else {
                crate::model_subscriptions::claude_secrets(&text)
            };
            for secret in secrets {
                crate::redact::hide_everywhere(&secret, false);
            }
            body["state"] = json!("succeeded");
            body["value"] = json!(text);
        }
        Err(state) => body["state"] = json!(state),
    }
    if let Err(e) = keep(pending, &body.to_string()) {
        // The workspace stays: the next poll finds the rotated login there (`recover`).
        crate::util::diagnostic(&format!(
            "Tico runner: could not keep a refreshed plan login: {e}"
        ));
        return;
    }
    if let Some(file) = outcome.ok().as_ref().and_then(turn_file) {
        // This computer's turns first: their old token stopped working when the refresh went through.
        crate::model_subscriptions::renew(&sid, &file);
    }
    let _ = std::fs::remove_dir_all(work);
}

/// A refresh's outcome when the login it left is there and could not be read now (too many open files, a disk error).
const UNREAD: &str = "unread";

/// A file a refresh left, None when there is none.
fn left(path: &Path) -> Result<Option<String>, &'static str> {
    match std::fs::read(path) {
        Ok(bytes) => Ok(String::from_utf8(bytes).ok()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(_) => Err(UNREAD),
    }
}

/// What `claude auth status` left in a refresh's workspace, judged with what it said (`refreshed`).
fn claude_refreshed(
    work: &Path,
    old: &Value,
    status: Option<&Value>,
) -> Result<Value, &'static str> {
    let config = work.join(".claude");
    let creds = left(&config.join(".credentials.json"))?;
    let settings = std::fs::read_to_string(config.join(".claude.json")).ok();
    refreshed(old, creds.as_deref(), settings.as_deref(), status)
}

/// Workspaces a stopped runner left: the outcome each holds is kept and sent like any other. A login rotated there is
/// the only copy of the plan's login, so it is never thrown away unsent.
fn recover(dir: &Path) {
    for sub in std::fs::read_dir(dir).into_iter().flatten().flatten() {
        for entry in std::fs::read_dir(sub.path())
            .into_iter()
            .flatten()
            .flatten()
        {
            let name = entry.file_name().to_string_lossy().to_string();
            if !name.starts_with("work-") {
                continue;
            }
            let work = entry.path();
            let Ok(job) = left(&work.join("job.json")) else {
                continue;
            };
            let job = job.and_then(|t| serde_json::from_str::<Value>(&t).ok());
            let Some((job, pending)) = job.and_then(|j| pending_path(dir, &j).map(|p| (j, p)))
            else {
                let _ = std::fs::remove_dir_all(&work); // the job was never kept: nothing was refreshed
                continue;
            };
            if pending.exists() {
                let _ = std::fs::remove_dir_all(&work);
                continue;
            }
            let old = serde_json::from_str::<Value>(&text_of(&job["value"])).unwrap_or_default();
            let outcome = if job["provider"] == "codex" {
                codex_refreshed(&work, &old, false)
            } else {
                claude_refreshed(&work, &old, None)
            };
            settle(&work, &pending, &job, outcome);
        }
    }
}

async fn run_refresh(
    work: &Path,
    job: &Value,
    old: &Value,
    limit: Duration,
) -> Result<Value, &'static str> {
    use std::os::unix::fs::DirBuilderExt;
    let exe =
        crate::env::which("claude", &std::env::var("PATH").unwrap_or_default()).ok_or("failed")?;
    if !old["claudeAiOauth"]["refreshToken"].is_string() {
        return Err("failed");
    }
    let mut oauth = old["claudeAiOauth"].as_object().cloned().ok_or("failed")?;
    oauth.insert("expiresAt".into(), json!(1000));
    let config = work.join(".claude");
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&config)
        .map_err(|_| "failed")?;
    // The job first: a crash from here on leaves what `recover` needs to tell what happened.
    keep(&work.join("job.json"), &job.to_string()).map_err(|_| "failed")?;
    keep(
        &config.join(".credentials.json"),
        &json!({"claudeAiOauth": oauth}).to_string(),
    )
    .map_err(|_| "failed")?;
    keep(
        &config.join(".claude.json"),
        &json!({"oauthAccount": old["oauthAccount"], "hasCompletedOnboarding": true}).to_string(),
    )
    .map_err(|_| "failed")?;
    let mut env: crate::env::Env = std::env::vars().collect();
    for name in crate::harness_tools::api_key_env("claude") {
        env.remove(&name);
    }
    for name in [
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
    ] {
        env.remove(name);
    }
    env.insert("HOME".into(), work.display().to_string());
    env.insert("CLAUDE_CONFIG_DIR".into(), config.display().to_string());
    // As the runner itself: the copy holds a refresh token, which no bot's turn may read or spend.
    let mut cmd = tokio::process::Command::new(exe);
    cmd.args(["auth", "status", "--json"])
        .env_clear()
        .envs(&env)
        .current_dir(work)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .kill_on_drop(true);
    // Whatever became of the command, the files say whether the login rotated: one that hung, or left a child holding its
    // output, may already have spent the old refresh token, and the copy here is then the only login there is.
    let out = tokio::time::timeout(limit, cmd.output()).await;
    let status: Option<Value> = out
        .ok()
        .and_then(|o| o.ok())
        .and_then(|o| serde_json::from_slice(&o.stdout).ok());
    claude_refreshed(work, old, status.as_ref())
}

fn codex_refreshed(work: &Path, old: &Value, signed_out: bool) -> Result<Value, &'static str> {
    left(&work.join("auth.json"))?;
    let file = crate::model_subscriptions::read_codex_auth(&work.join("auth.json"));
    let Some(new) = file.and_then(|text| serde_json::from_str::<Value>(&text).ok()) else {
        return Err(if signed_out { "rejected" } else { "failed" });
    };
    let (before, after) = (&old["tokens"], &new["tokens"]);
    if !after["access_token"]
        .as_str()
        .is_some_and(|token| !token.is_empty())
        || !after["refresh_token"]
            .as_str()
            .is_some_and(|token| !token.is_empty())
        || (after["access_token"] == before["access_token"]
            && after["refresh_token"] == before["refresh_token"])
        || (before["account_id"].is_string() && after["account_id"] != before["account_id"])
    {
        return Err(if signed_out { "rejected" } else { "failed" });
    }
    Ok(new)
}

async fn codex_refresh(work: &Path, job: &Value, old: &Value) -> Result<Value, &'static str> {
    if !old["tokens"]["refresh_token"]
        .as_str()
        .is_some_and(|token| !token.is_empty())
    {
        return Err("rejected");
    }
    keep(&work.join("job.json"), &job.to_string()).map_err(|_| "failed")?;
    keep(&work.join("auth.json"), &old.to_string()).map_err(|_| "failed")?;
    // As long as Claude's refresh gets, and within the server's lease: stopping Codex after it sent the single-use
    // refresh token and before it wrote the answer loses the login.
    let result = codex_session(
        work,
        None,
        "account/read",
        json!({"refreshToken": true}),
        false,
        REFRESH_TIMEOUT,
    )
    .await
    .map(|(reply, _)| reply);
    codex_refreshed(work, old, result.is_ok_and(|v| v["account"].is_null()))
}

async fn codex_usage(dir: &Path, job: &Value) -> Value {
    let home = dir
        .join("usage")
        .join(uuid::Uuid::new_v4().simple().to_string());
    let result = if keep(&home.join("config.toml"), "").is_ok() {
        let login = crate::hosts::codex::external_login(&job["token"], &job["account_id"]);
        let list = job["models"] == true;
        codex_session(
            &home,
            Some(login),
            "account/rateLimits/read",
            json!({}),
            list,
            crate::subscription_refresh::TIMEOUT,
        )
        .await
    } else {
        Err(())
    };
    let _ = std::fs::remove_dir_all(home);
    let Ok((reply, mut models)) = result else {
        return json!({"state": "failed"});
    };
    if job["display_names"] != true {
        if let Some(models) = models.as_mut() {
            crate::hosts::codex_models::without_names(models);
        }
    }
    let mut out = crate::subscription_refresh::codex_plan_windows(&reply);
    // The plan's own models, as its Codex lists them (hosts::codex_models): the server's model pickers offer these.
    // An empty list is sent too (the plan runs none); one past the report's cap is not, since a cut list hides models.
    let fits = |m: &Vec<Value>| m.len() <= crate::hosts::codex_models::MAX_MODELS;
    if let Some(models) = models.filter(|m| fits(m) && out["state"] == "succeeded") {
        out["codex_models"] = json!(models);
    }
    out
}

/// The models a Claude plan's Claude Code offers it (hosts::claude::listed): `initialize` on this computer's `claude`,
/// signed in with the plan's access token alone in a home of its own, so a computer whose own login is missing (a cloud
/// computer that runs only on company plans) still learns of a new model. No turn runs, and no refresh token is
/// written where Claude Code could spend it; it runs as the runner itself, as a refresh does, so no bot's process can
/// read the token from its environment. Asked at most once an hour per plan and per Claude Code file (a new
/// version is asked at once); None when it lists nothing, since an empty list would take every model off the pickers.
async fn plan_models(sid: &str, token: &str) -> Option<Vec<Value>> {
    let exe = crate::env::which("claude", &std::env::var("PATH").unwrap_or_default())?;
    if token.is_empty() {
        return None;
    }
    let version = crate::hosts::claude::stamp(&["claude".to_string()]).unwrap_or_default();
    let home = std::env::temp_dir().join(format!(
        "{}{}",
        crate::temp_names::PLAN_MODELS,
        uuid::Uuid::new_v4().simple()
    ));
    {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().mode(0o700).create(&home).ok()?;
    }
    let mut env: crate::env::Env = std::env::vars().collect();
    for name in crate::harness_tools::api_key_env("claude") {
        env.remove(&name);
    }
    for name in [
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ] {
        env.remove(name);
    }
    let dir = home.display().to_string();
    env.insert("CLAUDE_CODE_OAUTH_TOKEN".into(), token.to_string());
    env.insert("CLAUDE_CONFIG_DIR".into(), dir.clone());
    env.insert("HOME".into(), dir);
    let rows = crate::hosts::claude::listed::listed(
        &exe,
        &format!("plan:{sid}"),
        &version,
        Some(&env),
        true,
    )
    .await;
    let _ = std::fs::remove_dir_all(&home);
    (!rows.is_empty()).then_some(rows)
}

/// `method` on a fresh app-server in `home`, signed in with `login` and answered within `limit`, and with `list_models`
/// the login's models after it (hosts::codex_models, None when listing failed; it never fails the call).
async fn codex_session(
    home: &Path,
    login: Option<Value>,
    method: &str,
    params: Value,
    list_models: bool,
    limit: Duration,
) -> Result<(Value, Option<Vec<Value>>), ()> {
    use crate::subscription_refresh::{rpc, rpc_within};
    use std::process::Stdio;
    use tokio::io::AsyncWriteExt;

    let exe = crate::env::which("codex", &std::env::var("PATH").unwrap_or_default()).ok_or(())?;
    let spawned_ms = (crate::util::epoch_s() * 1000.0) as i64;
    let mut child = tokio::process::Command::new(exe);
    let env = std::env::vars().filter(|(key, _)| !crate::env::competing_codex_env(key));
    let store = if login.is_some() {
        r#"cli_auth_credentials_store="ephemeral""#
    } else {
        r#"cli_auth_credentials_store="file""#
    };
    let mut child = child
        .args([
            "app-server",
            "--listen",
            "stdio://",
            "-c",
            store,
            "-c",
            "features.plugins=false",
            "-c",
            "features.remote_plugin=false",
            "-c",
            "features.apps=false",
            "-c",
            "analytics.enabled=false",
            "-c",
            "check_for_update_on_startup=false",
        ])
        .env_clear()
        .envs(env)
        .env("HOME", home)
        .env("CODEX_HOME", home)
        .env(
            crate::hosts::codex_models::ORIGINATOR_ENV,
            crate::hosts::codex_models::CLIENT_NAME,
        )
        .current_dir(home)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| ())?;
    let mut stdin = child.stdin.take().ok_or(())?;
    let mut lines = crate::lines::lines(child.stdout.take().ok_or(())?);
    let result = async {
        rpc(&mut stdin, &mut lines, 1, "initialize", json!({
            "clientInfo": {"name": crate::hosts::codex_models::CLIENT_NAME, "version": "0.1"}, "capabilities": {"experimentalApi": true}
        })).await?;
        stdin.write_all(b"{\"method\":\"initialized\",\"params\":{}}\n").await.map_err(|_| ())?;
        let chatgpt = login.is_some();
        if let Some(login) = login {
            if rpc(&mut stdin, &mut lines, 2, "account/login/start", login).await?["type"] != "chatgptAuthTokens" {
                return Err(());
            }
        }
        let reply = rpc_within(&mut stdin, &mut lines, 3, method, params, limit).await?;
        let mut id = 3;
        let models = if !list_models {
            None
        } else if chatgpt {
            crate::hosts::codex_models::list_chatgpt(&mut stdin, &mut lines, &mut id, home, spawned_ms).await.ok()
        } else {
            crate::hosts::codex_models::list_all(&mut stdin, &mut lines, &mut id).await.ok()
        };
        Ok((reply, models))
    }.await;
    let _ = child.kill().await;
    result
}

/// `claude-cli/<version> (external, cli)`, as the CLI itself says it when it reads usage: the reset credits block
/// is answered to that agent (T3 Code, pingdotgg/t3code apps/server/src/provider/claudeResetCredits.ts, MIT).
fn cli_agent(version: &str) -> String {
    if version.is_empty() {
        "claude-cli (external, cli)".to_string()
    } else {
        format!("claude-cli/{version} (external, cli)")
    }
}

/// The User-Agent of a usage read (`cli_agent`), with the version of this computer's `claude`.
async fn user_agent() -> String {
    static SEEN: OnceLock<Mutex<Option<String>>> = OnceLock::new();
    let seen = SEEN.get_or_init(Default::default);
    if let Some(v) = seen.lock().unwrap().clone() {
        return v;
    }
    let mut version = String::new();
    if let Some(exe) = crate::env::which("claude", &std::env::var("PATH").unwrap_or_default()) {
        let mut cmd = tokio::process::Command::new(exe);
        cmd.arg("--version")
            .stdin(std::process::Stdio::null())
            .kill_on_drop(true);
        if let Ok(Ok(out)) = tokio::time::timeout(Duration::from_secs(10), cmd.output()).await {
            let text = String::from_utf8_lossy(&out.stdout).to_string();
            version = regex::Regex::new(r"(\d+\.\d+\.\d+)")
                .ok()
                .and_then(|r| r.captures(&text).map(|c| c[1].to_string()))
                .unwrap_or_default();
        }
    }
    let agent = cli_agent(&version);
    if !version.is_empty() {
        *seen.lock().unwrap() = Some(agent.clone());
    }
    agent
}

/// One usage read with a plan's access token, as the server's `UsageResult` (without its id).
async fn read_usage(token: &str) -> Value {
    if token.is_empty() {
        return json!({"state": "failed"});
    }
    let client = match crate::tls::http_builder()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(10))
        .timeout(USAGE_TIMEOUT)
        .build()
    {
        Ok(c) => c,
        Err(_) => return json!({"state": "failed"}),
    };
    let reply = client
        .get(USAGE_URL)
        .bearer_auth(token)
        .header("anthropic-beta", "oauth-2025-04-20")
        .header("User-Agent", user_agent().await)
        .header("Accept", "application/json")
        .send()
        .await;
    let Ok(reply) = reply else {
        return json!({"state": "failed"});
    };
    let status = reply.status().as_u16();
    if status == 429 {
        let wait = reply
            .headers()
            .get("retry-after")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.trim().parse::<u64>().ok());
        return json!({"state": "limited", "retry_after": wait});
    }
    if !(200..300).contains(&status) {
        return json!({"state": "failed"});
    }
    match reply.json::<Value>().await {
        Ok(v) => usage_of(&v, crate::util::epoch_s()),
        Err(_) => json!({"state": "failed"}),
    }
}

fn window(w: &Value) -> Option<Value> {
    let used = w["utilization"]
        .as_f64()
        .or_else(|| w["percent"].as_f64())?;
    let resets = w["resets_at"]
        .as_str()
        .filter(|r| !r.is_empty() && r.len() <= 40)?;
    used.is_finite()
        .then(|| json!({"used_percent": used.clamp(0.0, 100.0), "resets_at": resets}))
}

/// The windows of a `/api/oauth/usage` answer: the week, the 5-hour window when there is one, and each model's own
/// week (`limits[]` scoped to a model), and the reset credits usable at `now` (epoch seconds). No week: a failed read.
pub fn usage_of(v: &Value, now: f64) -> Value {
    let Some(week) = window(&v["seven_day"]) else {
        return json!({"state": "failed"});
    };
    let mut models = vec![];
    // The first model-scoped limit, kept or not: a turn's model-scoped week is that model's (backend
    // model_subscriptions.py `_with_model_week`, as T3 Code maps it).
    let mut scoped = Value::Null;
    for limit in v["limits"].as_array().into_iter().flatten() {
        let name = text_of(&limit["scope"]["model"]["display_name"]);
        if scoped.is_null() && !name.is_empty() && name.len() <= 80 {
            scoped = json!(name);
        }
        if name.is_empty() || name.len() > 80 || limit["is_active"] == false || models.len() >= 10 {
            continue;
        }
        if let Some(mut w) = window(limit) {
            w["model"] = json!(name);
            models.push(w);
        }
    }
    json!({"state": "succeeded", "seven_day": week, "five_hour": window(&v["five_hour"]), "models": models,
           "scoped_model": scoped,
           "reset_credits": reset_credits(&v["cedar_ember"], now)})
}

/// The most grants a usage read takes, and so the most reset options it can make (one per grant at most):
/// backend/claude_login.py `ResetCredits.options` takes as many.
const MAX_GRANTS: usize = 100;

/// A complete stamp (`2026-12-03T10:00:00Z`, `+02:00` or fractions allowed) for a day that exists, as epoch seconds.
fn stamp(text: &str) -> Option<f64> {
    static FORM: OnceLock<regex::Regex> = OnceLock::new();
    let form = FORM.get_or_init(|| {
        // ASCII digits only: Rust's `\d` also matches other scripts' digits, which are wider than one byte.
        regex::Regex::new(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})$")
            .unwrap()
    });
    if !form.is_match(text) {
        return None;
    }
    // `parse_iso` reads 2026-02-30 as March 2nd: the day must come back as written.
    let date = text.get(..10)?;
    let day = crate::util::parse_iso(&format!("{date}T00:00:00Z"));
    let same = text_of(&crate::util::iso(&json!(day)));
    (same.get(..10) == Some(date)).then(|| crate::util::parse_iso(text))
}

/// What a grant resets, as Claude Code groups them: one that gives back weekly usage is a Fable reset, else its
/// declared type, else what it clears.
fn grant_kind(grant: &Value) -> &'static str {
    if grant["gives_back_weekly"] == true {
        return "fable";
    }
    match grant["type"].as_str() {
        Some("session") => return "session",
        Some("weekly") => return "weekly",
        Some("full") => return "full",
        _ => {}
    }
    let clears: Vec<&Value> = grant["clears"].as_array().into_iter().flatten().collect();
    let session = clears.iter().any(|c| *c == "five_hour");
    let other = clears.iter().any(|c| *c != "five_hour");
    match (session, other) {
        (true, false) => "session",
        (false, true) => "weekly",
        _ => "full",
    }
}

/// The plan's reset credits from a usage read's `cedar_ember` block, read as T3 Code reads it
/// (claudeResetCredits.ts `claudeResetCreditsToContract`, MIT, copyright T3 Tools Inc.): only grants that are usable
/// now, not paused, not expired and well formed count, and only while the block's next grant is one of them. Grants of
/// one kind that expire together make one option, with how many resets they have left (at most 1,000 a grant, so at
/// most 100,000 an option) and when they expire, so the server can drop each one as it expires. Every group is sent
/// (at most `MAX_GRANTS`), soonest first within a kind; no grant's id leaves this computer. Null when the plan has none to
/// use.
pub fn reset_credits(block: &Value, now: f64) -> Value {
    if block["eligible"] != true {
        return Value::Null;
    }
    let well_formed = |id: &str| {
        (1..=40).contains(&id.len())
            && id
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'-')
    };
    // (id, resets left, expiry, kind) of each grant that can be used now.
    let mut live = vec![];
    for grant in block["grants"]
        .as_array()
        .into_iter()
        .flatten()
        .take(MAX_GRANTS)
    {
        let (Some(id), Some(left)) = (grant["id"].as_str(), grant["resets_left"].as_u64()) else {
            continue;
        };
        if !well_formed(id) || grant["paused"] == true || grant["usable_now"] != true {
            continue;
        }
        let ends = match &grant["ends_at"] {
            Value::Null => None,
            Value::String(t) => match stamp(t) {
                Some(at) if at > now => Some(crate::util::iso(&json!(at))),
                _ => continue,
            },
            _ => continue,
        };
        live.push((id, left.min(1000), ends, grant_kind(grant)));
    }
    let Some(next) = live
        .iter()
        .find(|g| block["next_grant_id"].as_str() == Some(g.0))
    else {
        return Value::Null;
    };
    let mut options = vec![];
    for kind in ["session", "weekly", "fable", "full"] {
        // (expiry, resets left) of this kind's grants by when they expire; one that never expires comes last.
        let mut groups: Vec<(Option<(f64, Value)>, u64)> = vec![];
        for g in live.iter().filter(|g| g.3 == kind && g.1 > 0) {
            let at =
                g.2.as_ref()
                    .map(|t| (crate::util::parse_iso(&text_of(t)), t.clone()));
            match groups.iter_mut().find(|(e, _)| *e == at) {
                Some((_, count)) => *count += g.1,
                None => groups.push((at, g.1)),
            }
        }
        groups.sort_by(|a, b| match (&a.0, &b.0) {
            (Some(x), Some(y)) => x.0.total_cmp(&y.0),
            (Some(_), None) => std::cmp::Ordering::Less,
            (None, Some(_)) => std::cmp::Ordering::Greater,
            (None, None) => std::cmp::Ordering::Equal,
        });
        for (at, count) in groups {
            let expires = at.map_or(Value::Null, |(_, t)| t);
            options.push(json!({"kind": kind, "count": count, "expires_at": expires}));
        }
    }
    let available: u64 = live.iter().map(|g| g.1).sum();
    if available == 0 {
        return Value::Null;
    }
    json!({"available": available, "next_expires_at": next.2, "options": options})
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::util::parse_iso;

    fn login(access: &str, refresh: &str) -> Value {
        json!({
            "claudeAiOauth": {"accessToken": access, "refreshToken": refresh, "expiresAt": 1, "scopes": ["user:inference"]},
            "oauthAccount": {"emailAddress": "ops@acme.example", "organizationUuid": "org-1"}
        })
    }

    /// More plans than one poll may report go in further polls, each within the server's limit, none left out.
    #[test]
    fn fifty_claude_plans_and_a_chatgpt_plan_fit_the_servers_limit() {
        let mut live: Vec<(String, i64)> = (0..50).map(|n| (format!("claude-{n}"), 3)).collect();
        live.push(("chatgpt-1".into(), 7));
        let sent = bodies(&live);
        assert_eq!(sent.len(), 2);
        assert!(sent
            .iter()
            .all(|b| b["live"].as_array().unwrap().len() <= 50));
        let named: Vec<&str> = sent
            .iter()
            .flat_map(|b| b["live"].as_array().unwrap().iter())
            .map(|p| p["subscription"].as_str().unwrap())
            .collect();
        assert_eq!(named.len(), 51);
        assert_eq!(named[50], "chatgpt-1");
        assert_eq!(bodies(&[]), vec![json!({"live": []})]);
    }

    /// A plan's new token in the first poll's answer is stored at once, though a later poll for the rest fails.
    #[tokio::test]
    async fn a_first_answers_token_is_kept_when_a_later_poll_fails() {
        use std::io::{Read, Write};
        let id = format!("plan-{}", uuid::Uuid::new_v4().simple());
        let tokens = json!({"access_token": "old-access", "account_id": "acct-1"});
        let held: Vec<_> = (0..=MAX_LIVE)
            .map(|n| crate::codex_plans::hold(&format!("{id}-{n}"), 1, &tokens))
            .collect();
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let first = format!("{id}-0");
        let value = json!({"auth_mode": "chatgptAuthTokens", "tokens": {"access_token": "new-access", "account_id": "acct-1"}}).to_string();
        std::thread::spawn(move || {
            for (n, sock) in listener.incoming().enumerate() {
                let mut sock = sock.unwrap();
                let _ = sock.read(&mut [0u8; 65536]);
                let (status, body) = if n == 0 {
                    ("200 OK", json!({"tokens": [{"subscription": first, "revision": 2, "value": value}], "refreshes": [], "usage": []}).to_string())
                } else {
                    (
                        "500 Internal Server Error",
                        json!({"error": "down"}).to_string(),
                    )
                };
                let reply = format!("HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
                let _ = sock.write_all(reply.as_bytes());
            }
        });
        let dir =
            std::env::temp_dir().join(format!("tico-logins-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": format!("http://127.0.0.1:{port}"), "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = crate::config::Config::load(&path).unwrap();
        let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Arc::new(Runner::new(
            config,
            client,
            crate::state::State::open(&dir.join("state")).unwrap(),
        ));
        assert!(Logins::default().poll(&runner, true).await.is_err());
        let got = crate::codex_plans::newer(&format!("{id}-0"), "old-access", Duration::ZERO).await;
        assert_eq!(got.unwrap()["access_token"], "new-access");
        drop(held);
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_turn_file_never_holds_the_refresh_token() {
        let file = turn_file(&login("sk-ant-oat01-access", "sk-ant-ort01-refresh")).unwrap();
        assert!(
            file.contains("sk-ant-oat01-access") && !file.contains("refresh"),
            "{file}"
        );
        assert!(!file.contains("ops@acme.example"));
    }

    #[test]
    fn a_refresh_counts_only_when_both_tokens_rotated() {
        let old = login("a1", "r1");
        let new = login("a2", "r2");
        let got = refreshed(
            &old,
            Some(&new.to_string()),
            None,
            Some(&json!({"loggedIn": true})),
        )
        .unwrap();
        assert_eq!(got["claudeAiOauth"]["accessToken"], "a2");
        assert_eq!(got["oauthAccount"]["emailAddress"], "ops@acme.example");
        // Nothing rotated (offline): failed, tried again later.
        assert_eq!(
            refreshed(&old, Some(&old.to_string()), None, None),
            Err("failed")
        );
        // A spent refresh token blanks the file and the CLI says signed out: the login is gone.
        assert_eq!(
            refreshed(&old, Some(""), None, Some(&json!({"loggedIn": false}))),
            Err("rejected")
        );
        // Blank but no verdict: not enough to send the plan to Reconnect.
        assert_eq!(refreshed(&old, Some(""), None, None), Err("failed"));
        // The account the CLI left is kept only when it is the same one.
        let other = json!({"oauthAccount": {"emailAddress": "else@acme.example"}}).to_string();
        let got = refreshed(&old, Some(&new.to_string()), Some(&other), None).unwrap();
        assert_eq!(got["oauthAccount"]["emailAddress"], "ops@acme.example");
    }

    #[test]
    fn usage_reads_the_week_the_five_hours_and_each_models_week() {
        let v = json!({
            "five_hour": null,
            "seven_day": {"utilization": 42.5, "resets_at": "2026-11-20T10:00:00Z"},
            "limits": [
                {"kind": "weekly", "percent": 97, "resets_at": "2026-11-20T10:00:00Z", "is_active": true,
                 "scope": {"model": {"display_name": "Opus"}}},
                {"kind": "weekly", "percent": 10, "resets_at": "2026-11-20T10:00:00Z", "is_active": false,
                 "scope": {"model": {"display_name": "Sonnet"}}},
                {"kind": "weekly", "percent": 10, "resets_at": "2026-11-20T10:00:00Z"}
            ]
        });
        let got = usage_of(&v, 0.0);
        assert_eq!(got["state"], "succeeded");
        assert_eq!(got["seven_day"]["used_percent"], 42.5);
        assert!(got["five_hour"].is_null());
        assert_eq!(
            got["models"],
            json!([{"model": "Opus", "used_percent": 97.0, "resets_at": "2026-11-20T10:00:00Z"}])
        );
        assert_eq!(got["scoped_model"], "Opus");
        // The first model-scoped limit is named even when it is not kept (inactive, or no reset): a turn's model
        // week is that model's, never the next one's.
        let first_dropped = json!({"seven_day": v["seven_day"], "limits": [
            {"kind": "weekly", "percent": 10},
            {"kind": "weekly", "percent": 50, "is_active": false, "scope": {"model": {"display_name": "Haiku"}}},
            {"kind": "weekly", "percent": 97, "resets_at": "2026-11-20T10:00:00Z", "scope": {"model": {"display_name": "Opus"}}}
        ]});
        let got = usage_of(&first_dropped, 0.0);
        assert_eq!(
            (
                got["scoped_model"].clone(),
                got["models"][0]["model"].clone()
            ),
            (json!("Haiku"), json!("Opus"))
        );
        assert_eq!(
            usage_of(&json!({"five_hour": {"utilization": 3}}), 0.0)["state"],
            "failed"
        );
    }

    #[test]
    fn usage_reads_the_plans_reset_credits_that_can_be_used_now() {
        // The `cedar_ember` block as T3 Code reads it (claudeResetCredits.ts:130-230): only grants usable now, not
        // paused, not expired and with resets left count, grouped by what they reset.
        let now = parse_iso("2026-11-28T12:00:00Z");
        let block = json!({
            "eligible": true,
            "next_grant_id": "g_week",
            "grants": [
                {"id": "g_week", "resets_left": 2, "usable_now": true, "type": "weekly", "ends_at": "2026-12-03T10:00:00Z"},
                {"id": "g_five", "resets_left": 1, "usable_now": true, "clears": ["five_hour"], "ends_at": null},
                {"id": "g_fable", "resets_left": 1, "usable_now": true, "gives_back_weekly": true},
                {"id": "g_both", "resets_left": 1, "usable_now": true, "clears": ["five_hour", "seven_day"],
                 "ends_at": "2026-12-01T00:00:00+02:00"},
                {"id": "g_paused", "resets_left": 5, "usable_now": true, "paused": true, "type": "weekly"},
                {"id": "g_later", "resets_left": 5, "usable_now": false, "type": "weekly"},
                {"id": "g_gone", "resets_left": 5, "usable_now": true, "type": "weekly", "ends_at": "2026-11-28T11:59:59Z"},
                {"id": "g_bad_day", "resets_left": 5, "usable_now": true, "type": "weekly", "ends_at": "2026-02-30T10:00:00Z"},
                {"id": "g_used", "resets_left": 0, "usable_now": true, "type": "session"},
                {"id": "BAD ID", "resets_left": 5, "usable_now": true, "type": "weekly"},
                {"id": "g_neg", "resets_left": -1, "usable_now": true, "type": "weekly"}
            ]
        });
        let got = reset_credits(&block, now);
        assert_eq!(
            got,
            json!({
                "available": 5,
                "next_expires_at": "2026-12-03T10:00:00+00:00",
                "options": [
                    {"kind": "session", "count": 1, "expires_at": null},
                    {"kind": "weekly", "count": 2, "expires_at": "2026-12-03T10:00:00+00:00"},
                    {"kind": "fable", "count": 1, "expires_at": null},
                    {"kind": "full", "count": 1, "expires_at": "2026-11-30T22:00:00+00:00"}
                ]
            })
        );
        // Not eligible, no block, or a next grant that cannot be used now: no credits to show.
        assert!(
            reset_credits(&json!({"eligible": false, "grants": block["grants"]}), now).is_null()
        );
        assert!(reset_credits(&Value::Null, now).is_null());
        let mut stale = block.clone();
        stale["next_grant_id"] = json!("g_paused");
        assert!(reset_credits(&stale, now).is_null());
        // A usage read carries them beside its windows.
        let v = json!({"seven_day": {"utilization": 42.5, "resets_at": "2026-11-30T10:00:00Z"}, "cedar_ember": block});
        assert_eq!(usage_of(&v, now)["reset_credits"]["available"], 5);
        assert!(usage_of(&json!({"seven_day": v["seven_day"]}), now)["reset_credits"].is_null());
    }

    #[test]
    fn grants_of_one_kind_keep_each_expiry_and_their_whole_count() {
        // Two weekly grants that expire on different days are two options, soonest first whichever order they came in,
        // so the server can drop the first when it expires and keep the second. Counts add up past 1,000.
        let now = parse_iso("2026-11-28T12:00:00Z");
        let early = json!({"id": "g_a", "resets_left": 600, "usable_now": true, "type": "weekly", "ends_at": "2026-12-01T00:00:00Z"});
        let late = json!({"id": "g_b", "resets_left": 600, "usable_now": true, "type": "weekly", "ends_at": "2026-12-09T00:00:00Z"});
        let same = json!({"id": "g_c", "resets_left": 5000, "usable_now": true, "type": "weekly", "ends_at": "2026-12-09T00:00:00Z"});
        let forever = json!({"id": "g_d", "resets_left": 1, "usable_now": true, "type": "weekly"});
        let want = json!([
            {"kind": "weekly", "count": 600, "expires_at": "2026-12-01T00:00:00+00:00"},
            {"kind": "weekly", "count": 1600, "expires_at": "2026-12-09T00:00:00+00:00"},
            {"kind": "weekly", "count": 1, "expires_at": null}
        ]);
        for grants in [
            vec![&early, &late, &same, &forever],
            vec![&forever, &same, &late, &early],
        ] {
            let block = json!({"eligible": true, "next_grant_id": "g_a", "grants": grants});
            let got = reset_credits(&block, now);
            assert_eq!(got["options"], want, "{grants:?}");
            assert_eq!(got["available"], 2201);
        }
    }

    #[test]
    fn every_expiry_group_is_sent_so_none_is_lost_from_the_count() {
        // 21 weekly grants that each expire on their own day are 21 options; none is cut, so the server's count (the
        // sum of the options it keeps) is the runner's.
        let now = parse_iso("2026-11-28T12:00:00Z");
        let grants: Vec<Value> = (1..=21)
            .map(|d| json!({"id": format!("g_{d}"), "resets_left": 1, "usable_now": true, "type": "weekly",
                            "ends_at": format!("2026-12-{d:02}T00:00:00Z")}))
            .collect();
        let got = reset_credits(
            &json!({"eligible": true, "next_grant_id": "g_1", "grants": grants}),
            now,
        );
        let options = got["options"].as_array().unwrap();
        assert_eq!(options.len(), 21);
        assert_eq!(
            options
                .iter()
                .map(|o| o["count"].as_u64().unwrap())
                .sum::<u64>(),
            21
        );
        assert_eq!(got["available"], 21);
    }

    #[test]
    fn a_stamp_with_other_digits_is_refused_never_a_panic() {
        // `\d` would match an Arabic-Indic one (two bytes), and slicing the first 10 bytes would cut it.
        assert_eq!(stamp("2026-11-2\u{0661}T10:00:00Z"), None);
        assert_eq!(stamp("\u{0662}026-11-21T10:00:00Z"), None);
        assert_eq!(
            stamp("2026-11-21T10:00:00Z"),
            Some(parse_iso("2026-11-21T10:00:00Z"))
        );
    }

    #[test]
    fn usage_is_read_as_the_cli_reads_it_with_reset_credits() {
        assert!(USAGE_URL.ends_with("/api/oauth/usage?cedar_ember=1&skip_spend=1"));
        assert_eq!(cli_agent("2.1.332"), "claude-cli/2.1.332 (external, cli)");
        assert_eq!(cli_agent(""), "claude-cli (external, cli)");
    }

    fn model(slug: &str, hidden: bool) -> Value {
        json!({"id": slug, "model": slug, "displayName": slug.to_uppercase(), "hidden": hidden, "defaultReasoningEffort": "low",
               "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": ""},
                                             {"reasoningEffort": "high", "description": ""}]})
    }

    /// T3 Code lists a ChatGPT login's models through every page of model/list, without hidden ones, and lists again
    /// once the app-server's online refresh has rewritten models_cache.json. The plan's usage read does the same when
    /// its job asks (`models`), with Tico's originator set at spawn.
    /// A company Claude plan's models come from Claude Code's `initialize` signed in with the plan's token alone: the
    /// computer's own key is not passed, nothing is asked again within the hour, and a list of none is not sent.
    #[tokio::test]
    async fn a_claude_plans_models_are_asked_of_claude_code_with_the_plans_token() {
        use std::os::unix::fs::PermissionsExt;
        let _guard = crate::readiness::probe_tests::PATH_LOCK.lock().await;
        let dir = scratch();
        let bin = dir.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        let script = format!(
            r#"#!/bin/sh
echo "$CLAUDE_CODE_OAUTH_TOKEN ${{ANTHROPIC_API_KEY:-nokey}} $HOME" >> '{dir}/asked'
read -r line
case "$line" in *'"initialize"'*) ;; *) exit 3;; esac
if [ "$CLAUDE_CODE_OAUTH_TOKEN" = empty ]; then models='[]'; else
models='[{{"value":"default","resolvedModel":"claude-opus-5-6","displayName":"Default (recommended)","supportedEffortLevels":["high","max"]}},{{"value":"sonnet","resolvedModel":"claude-sonnet-5-6","displayName":"Sonnet 5.6","supportedEffortLevels":["high"]}}]'
fi
echo "{{\"type\":\"control_response\",\"response\":{{\"subtype\":\"success\",\"request_id\":\"tico-models\",\"response\":{{\"models\":$models}}}}}}"
exit 0
"#,
            dir = dir.display()
        );
        let exe = bin.join("claude");
        std::fs::write(&exe, script).unwrap();
        std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755)).unwrap();
        let before = std::env::var("PATH").unwrap_or_default();
        std::env::set_var("PATH", format!("{}:{before}", bin.display()));
        std::env::set_var("ANTHROPIC_API_KEY", "computer-key");
        let sid = uuid::Uuid::new_v4().simple().to_string();
        let first = plan_models(&sid, "plan-token").await;
        let again = plan_models(&sid, "plan-token").await;
        let none = plan_models(&format!("{sid}-2"), "empty").await;
        std::env::remove_var("ANTHROPIC_API_KEY");
        std::env::set_var("PATH", before);
        let asked = std::fs::read_to_string(dir.join("asked")).unwrap_or_default();
        let _ = std::fs::remove_dir_all(&dir);
        let want = json!([
            {"slug": "claude-opus-5-6", "efforts": ["high", "max"], "default_effort": null, "display_name": null},
            {"slug": "claude-sonnet-5-6", "efforts": ["high"], "default_effort": null, "display_name": "Sonnet 5.6"}
        ]);
        assert_eq!(first.map(Value::from), Some(want.clone()));
        assert_eq!(
            again.map(Value::from),
            Some(want),
            "the hour's list, not a second ask"
        );
        assert_eq!(none, None, "a list of none is not sent");
        let lines: Vec<&str> = asked.lines().collect();
        assert_eq!(lines.len(), 2, "{asked}");
        let first_ask: Vec<&str> = lines[0].split(' ').collect();
        assert_eq!(first_ask[..2], ["plan-token", "nokey"], "{asked}");
        assert!(
            first_ask[2].contains("tico-plan-models-"),
            "a home of its own: {asked}"
        );
    }

    #[tokio::test]
    async fn a_plan_usage_read_lists_the_plans_codex_models_after_the_catalog_refresh() {
        use std::os::unix::fs::PermissionsExt;
        let _guard = crate::readiness::probe_tests::PATH_LOCK.lock().await;
        let dir = scratch();
        let bin = dir.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        // Before the refresh the cache still has an old catalog; after it, the plan's own.
        for (name, data) in [
            ("r1p1", json!([model("gpt-old", false)])),
            ("r1p2", json!([])),
            (
                "r2p1",
                json!([
                    model("gpt-6.2-sol", false),
                    model("codex-auto-review", true)
                ]),
            ),
            ("r2p2", json!([model("gpt-6.1-terra", false)])),
        ] {
            std::fs::write(dir.join(format!("{name}.json")), data.to_string()).unwrap();
        }
        let reset = crate::util::epoch_s() as i64 + 2 * 86400;
        let script = format!(
            r#"#!/bin/sh
[ "$1" = app-server ] || exit 2
echo "$CODEX_INTERNAL_ORIGINATOR_OVERRIDE" > '{dir}/originator'
round=1
while IFS= read -r line; do
  id=$(printf '%s' "$line" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')
  case "$line" in
    *'"initialize"'*) echo "{{\"id\":$id,\"result\":{{}}}}";;
    *'"account/login/start"'*) echo "{{\"id\":$id,\"result\":{{\"type\":\"chatgptAuthTokens\"}}}}";;
    *'"account/rateLimits/read"'*)
      echo "{{\"id\":$id,\"result\":{{\"rateLimits\":{{\"primary\":{{\"usedPercent\":42,\"windowDurationMins\":10080,\"resetsAt\":{reset}}}}}}}}}"
      printf '{{"fetched_at":"%s","models":[]}}' "$(date -u +%Y-%m-%dT%H:%M:%S.999Z)" > "$CODEX_HOME/models_cache.json";;
    *'"model/list"'*'"cursor"'*)
      printf '{{"id":%s,"result":{{"nextCursor":null,"data":' "$id"; cat '{dir}'/r${{round}}p2.json; echo '}}}}'; round=2;;
    *'"model/list"'*)
      printf '{{"id":%s,"result":{{"nextCursor":"p2","data":' "$id"; cat '{dir}'/r${{round}}p1.json; echo '}}}}';;
  esac
done
"#,
            dir = dir.display()
        );
        let exe = bin.join("codex");
        std::fs::write(&exe, script).unwrap();
        std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755)).unwrap();
        let before = std::env::var("PATH").unwrap_or_default();
        std::env::set_var("PATH", format!("{}:{before}", bin.display()));
        let asked = codex_usage(
            &dir,
            &json!({"provider": "codex", "token": "t", "account_id": "a", "models": true}),
        )
        .await;
        let plain = codex_usage(
            &dir,
            &json!({"provider": "codex", "token": "t", "account_id": "a"}),
        )
        .await;
        let named = codex_usage(
            &dir,
            &json!({"provider": "codex", "token": "t", "account_id": "a", "models": true, "display_names": true}),
        )
        .await;
        std::env::set_var("PATH", before);
        let originator = std::fs::read_to_string(dir.join("originator")).unwrap_or_default();
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(asked["state"], "succeeded", "{asked}");
        assert_eq!(asked["seven_day"]["used_percent"], 42.0);
        let efforts = json!(["low", "high"]);
        assert_eq!(
            asked["codex_models"],
            json!([{"slug": "gpt-6.2-sol", "efforts": efforts, "default_effort": "low"},
                   {"slug": "gpt-6.1-terra", "efforts": efforts, "default_effort": "low"}])
        );
        assert_eq!(originator.trim(), crate::hosts::codex_models::CLIENT_NAME);
        assert_eq!(plain["state"], "succeeded");
        assert!(plain.get("codex_models").is_none(), "{plain}");
        assert_eq!(named["codex_models"][0]["display_name"], "GPT-6.2-SOL");
    }

    /// A plan usage read whose `model/list` is answered by `answer` (shell, with `$id` and `$round`, 1 before the
    /// catalog refresh and 2 after it; it sets `round=2` itself once the first list ends).
    async fn usage_listing(answer: &str) -> Value {
        let _guard = crate::readiness::probe_tests::PATH_LOCK.lock().await;
        let dir = scratch();
        let bin = dir.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        let reset = crate::util::epoch_s() as i64 + 2 * 86400;
        let script = format!(
            r#"#!/bin/sh
[ "$1" = app-server ] || exit 2
round=1
while IFS= read -r line; do
  id=$(printf '%s' "$line" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')
  case "$line" in
    *'"initialize"'*) echo "{{\"id\":$id,\"result\":{{}}}}";;
    *'"account/login/start"'*) echo "{{\"id\":$id,\"result\":{{\"type\":\"chatgptAuthTokens\"}}}}";;
    *'"account/rateLimits/read"'*)
      echo "{{\"id\":$id,\"result\":{{\"rateLimits\":{{\"primary\":{{\"usedPercent\":42,\"windowDurationMins\":10080,\"resetsAt\":{reset}}}}}}}}}"
      printf '{{"fetched_at":"%s","models":[]}}' "$(date -u +%Y-%m-%dT%H:%M:%S.999Z)" > "$CODEX_HOME/models_cache.json";;
    *'"model/list"'*) {answer};;
  esac
done
"#
        );
        crate::util::write_script(&bin.join("codex"), &script);
        let before = std::env::var("PATH").unwrap_or_default();
        std::env::set_var("PATH", format!("{}:{before}", bin.display()));
        let got = codex_usage(
            &dir,
            &json!({"provider": "codex", "token": "t", "account_id": "a", "models": true}),
        )
        .await;
        std::env::set_var("PATH", before);
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(got["state"], "succeeded", "{got}");
        got
    }

    fn page_of(id: &str, page: &Value) -> String {
        format!("printf '{{\"id\":%s,\"result\":%s}}\\n' \"{id}\" '{page}'")
    }

    /// A model/list whose pages never end is no list: the usage still goes, the cut catalog does not.
    #[tokio::test]
    async fn a_model_list_that_never_ends_sends_no_models() {
        let page = json!({"nextCursor": "again", "data": [model("gpt-6.2-sol", false)]});
        let got = usage_listing(&page_of("$id", &page)).await;
        assert!(got.get("codex_models").is_none(), "{got}");
    }

    /// A plan that lists no model it can run says so: the server then offers none of its Codex models.
    #[tokio::test]
    async fn a_plan_that_lists_no_visible_model_sends_an_empty_list() {
        let page = json!({"nextCursor": null, "data": [model("codex-auto-review", true)]});
        let got = usage_listing(&format!("{}; round=2", page_of("$id", &page))).await;
        assert_eq!(got["codex_models"], json!([]), "{got}");
    }

    /// When the list after the catalog refresh fails, the list from before it is not sent in its place.
    #[tokio::test]
    async fn a_failed_list_after_the_refresh_sends_no_models() {
        let page = json!({"nextCursor": null, "data": [model("gpt-old", false)]});
        let answer = format!(
            r#"if [ $round = 1 ]; then {}; round=2; else echo "{{\"id\":$id,\"error\":{{\"code\":-32603,\"message\":\"down\"}}}}"; fi"#,
            page_of("$id", &page)
        );
        let got = usage_listing(&answer).await;
        assert!(got.get("codex_models").is_none(), "{got}");
    }

    /// A list longer than the report takes is left out whole, never cut, so the server never refuses the usage.
    #[tokio::test]
    async fn a_list_past_the_report_cap_is_left_out() {
        let many: Vec<Value> = (0..=crate::hosts::codex_models::MAX_MODELS)
            .map(|n| model(&format!("gpt-{n}"), false))
            .collect();
        let page = json!({"nextCursor": null, "data": many});
        let got = usage_listing(&format!("{}; round=2", page_of("$id", &page))).await;
        assert!(got.get("codex_models").is_none(), "{got}");
    }

    fn scratch() -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "tico-claude-login-{}",
            uuid::Uuid::new_v4().simple()
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    /// A turn here on plan `sid` at `revision`, holding `token`; its config directory.
    fn turn_on(
        state: &Path,
        sid: &str,
        revision: i64,
        token: &str,
    ) -> (Vec<crate::model_subscriptions::Delivered>, PathBuf) {
        let file = json!({"claudeAiOauth": {"accessToken": token}}).to_string();
        let item = json!([{"id": sid, "runtime": "claude", "kind": "claude_login", "file": ".credentials.json",
                           "home_env": "CLAUDE_CONFIG_DIR", "value": file, "revision": revision,
                           "billing": "subscription"}]);
        let mut env: crate::env::Env =
            [("HOME".into(), state.join("bot").display().to_string())].into();
        let mut got = crate::model_subscriptions::apply(
            state,
            &item,
            &mut env,
            &mut vec![],
            &mut Default::default(),
        );
        crate::model_subscriptions::start(&mut got, "claude", &mut env).unwrap();
        let home = PathBuf::from(&env["CLAUDE_CONFIG_DIR"]);
        (got, home)
    }

    fn revision_of(sid: &str) -> Option<i64> {
        crate::model_subscriptions::live_logins()
            .into_iter()
            .find(|(p, _)| p == sid)
            .map(|(_, r)| r)
    }

    #[test]
    fn a_refresh_rewrites_the_turns_at_once_and_their_revision_only_when_the_server_answers() {
        let (state, dir) = (scratch(), scratch());
        let sid = format!("cl{}", uuid::Uuid::new_v4().simple());
        let (mut turn, home) = turn_on(&state, &sid, 4, "sk-ant-oat01-old-synthetic");
        let job = json!({"lease": "lease-a", "subscription": sid, "revision": 4,
                         "value": login("sk-ant-oat01-old-synthetic", "r1").to_string()});
        let (work, pending) = (
            work_path(&dir, &job).unwrap(),
            pending_path(&dir, &job).unwrap(),
        );
        std::fs::create_dir_all(&work).unwrap();
        settle(
            &work,
            &pending,
            &job,
            Ok(login("sk-ant-oat01-new-synthetic", "r2")),
        );
        // Kept before the workspace went; the turn has the new token, still recorded at the old revision.
        let sent: Value =
            serde_json::from_str(&std::fs::read_to_string(&pending).unwrap()).unwrap();
        assert_eq!(sent["state"], "succeeded");
        assert!(!work.exists());
        assert!(std::fs::read_to_string(home.join(".credentials.json"))
            .unwrap()
            .contains("new-synthetic"));
        assert_eq!(revision_of(&sid), Some(4));
        // Kept by the server as revision 5: the turn is at 5.
        acknowledged(&sid, &sent, &json!({"stored": true, "revision": 5}));
        assert_eq!(revision_of(&sid), Some(5));
        // A Reconnect took the plan first: the turn asks for the server's login, whatever it had.
        acknowledged(&sid, &sent, &json!({"stored": false}));
        assert_eq!(revision_of(&sid), Some(0));
        crate::model_subscriptions::finish(&mut turn);
        let _ = std::fs::remove_dir_all(&state);
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_workspace_left_by_a_crash_is_kept_and_sent_never_lost() {
        let dir = scratch();
        let old = login("sk-ant-oat01-old-synthetic", "r1");
        let job = |lease: &str| json!({"lease": lease, "subscription": "sub-1", "revision": 2, "value": old.to_string()});
        // Rotated before the crash: the only copy of the login, kept as this lease's outcome.
        let rotated = work_path(&dir, &job("lease-r")).unwrap();
        std::fs::create_dir_all(rotated.join(".claude")).unwrap();
        keep(&rotated.join("job.json"), &job("lease-r").to_string()).unwrap();
        keep(
            &rotated.join(".claude/.credentials.json"),
            &login("sk-ant-oat01-new-synthetic", "r2").to_string(),
        )
        .unwrap();
        // Never ran: nothing rotated, a failure the server tries again.
        let idle = work_path(&dir, &job("lease-i")).unwrap();
        std::fs::create_dir_all(idle.join(".claude")).unwrap();
        keep(&idle.join("job.json"), &job("lease-i").to_string()).unwrap();
        keep(&idle.join(".claude/.credentials.json"), &old.to_string()).unwrap();
        recover(&dir);
        let read = |lease: &str| -> Value {
            serde_json::from_str(
                &std::fs::read_to_string(pending_path(&dir, &job(lease)).unwrap()).unwrap(),
            )
            .unwrap()
        };
        assert_eq!(read("lease-r")["state"], "succeeded");
        assert!(text_of(&read("lease-r")["value"]).contains("new-synthetic"));
        assert_eq!(read("lease-i")["state"], "failed");
        assert!(!rotated.exists() && !idle.exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Claude Code spent the old refresh token, wrote the new login and then never ended: the login is still kept.
    #[tokio::test]
    async fn a_refresh_that_hangs_after_it_rotated_the_login_keeps_the_new_one() {
        let _guard = crate::readiness::probe_tests::PATH_LOCK.lock().await;
        let dir = scratch();
        let bin = dir.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        let new = login("sk-ant-oat01-new-synthetic", "r2");
        std::fs::write(dir.join("new.json"), new.to_string()).unwrap();
        crate::util::write_script(
            &bin.join("claude"),
            &format!(
                "#!/bin/sh\ncat '{}' > \"$CLAUDE_CONFIG_DIR/.credentials.json\"\nexec sleep 30\n",
                dir.join("new.json").display()
            ),
        );
        let old = login("sk-ant-oat01-old-synthetic", "r1");
        let job = json!({"lease": "lease-h", "subscription": "sub-1", "revision": 2, "value": old.to_string()});
        let work = work_path(&dir, &job).unwrap();
        let before = std::env::var("PATH").unwrap_or_default();
        std::env::set_var("PATH", format!("{}:{before}", bin.display()));
        let got = run_refresh(&work, &job, &old, Duration::from_secs(3)).await;
        std::env::set_var("PATH", before);
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(
            got.map(|v| v["claudeAiOauth"]["refreshToken"].clone()),
            Ok(json!("r2"))
        );
    }

    /// A Codex refresh slower than an ordinary app-server call still lands: Codex writes the login only at its end.
    #[tokio::test]
    async fn a_slow_codex_refresh_is_waited_for() {
        let guard = crate::readiness::probe_tests::PATH_LOCK.lock().await;
        let dir = scratch();
        let bin = dir.join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        let auth = |access: &str, refresh: &str| json!({"tokens": {"access_token": access, "refresh_token": refresh, "account_id": "acct-1"}});
        std::fs::write(dir.join("new.json"), auth("new-access", "r2").to_string()).unwrap();
        crate::util::write_script(
            &bin.join("codex"),
            &format!(
                r#"#!/bin/sh
while IFS= read -r line; do
  case "$line" in
    *'"initialize"'*) echo '{{"id":1,"result":{{}}}}';;
    *'"account/read"'*)
      : > '{dir}/asked'
      sleep 17
      cat '{dir}/new.json' > "$CODEX_HOME/auth.json"
      echo '{{"id":3,"result":{{"account":{{"type":"chatgpt"}}}}}}';;
  esac
done
"#,
                dir = dir.display()
            ),
        );
        let old = auth("old-access", "r1");
        let job = json!({"lease": "lease-c", "subscription": "sub-1", "provider": "codex", "revision": 2, "value": old.to_string()});
        let work = work_path(&dir, &job).unwrap();
        let before = std::env::var("PATH").unwrap_or_default();
        std::env::set_var("PATH", format!("{}:{before}", bin.display()));
        let refresh = tokio::spawn(async move { codex_refresh(&work, &job, &old).await });
        let asked = dir.join("asked");
        for _ in 0..400 {
            if asked.exists() || refresh.is_finished() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        // Codex runs already: the other tests that set PATH need not wait for it.
        std::env::set_var("PATH", before);
        drop(guard);
        let got = refresh.await.unwrap();
        let _ = std::fs::remove_dir_all(&dir);
        assert_eq!(
            got.map(|v| v["tokens"]["refresh_token"].clone()),
            Ok(json!("r2"))
        );
    }

    /// A login that cannot be read at this moment is not a login that is gone.
    #[test]
    fn a_workspace_that_cannot_be_read_now_stays_for_the_next_poll() {
        let dir = scratch();
        let job = json!({"lease": "lease-u", "subscription": "sub-1", "revision": 2,
                         "value": login("sk-ant-oat01-old-synthetic", "r1").to_string()});
        let work = work_path(&dir, &job).unwrap();
        // A folder in the file's place: any read of it fails, and it is not missing.
        std::fs::create_dir_all(work.join("job.json")).unwrap();
        recover(&dir);
        assert!(work.exists(), "the job could not be read");
        std::fs::remove_dir(work.join("job.json")).unwrap();
        keep(&work.join("job.json"), &job.to_string()).unwrap();
        let creds = work.join(".claude/.credentials.json");
        std::fs::create_dir_all(&creds).unwrap();
        recover(&dir);
        assert!(work.exists(), "the login could not be read");
        std::fs::remove_dir(&creds).unwrap();
        keep(
            &creds,
            &login("sk-ant-oat01-new-synthetic", "r2").to_string(),
        )
        .unwrap();
        recover(&dir);
        let sent = std::fs::read_to_string(pending_path(&dir, &job).unwrap()).unwrap();
        assert!(!work.exists() && sent.contains("new-synthetic"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// A proxy's 403, or this computer's own sign-in refused, says nothing about the lease: the login is sent again.
    #[tokio::test]
    async fn a_refusal_that_is_not_about_the_lease_keeps_the_login() {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            let answers = [
                ("403 Forbidden", "<html>blocked</html>".to_string()),
                (
                    "401 Unauthorized",
                    json!({"error": {"code": "unauthorized", "detail": "Sign in"}}).to_string(),
                ),
                (
                    "404 Not Found",
                    json!({"error": {"code": "not_found", "detail": "That plan has no managed login"}}).to_string(),
                ),
            ];
            for ((status, body), sock) in answers.into_iter().zip(listener.incoming()) {
                let mut sock = sock.unwrap();
                let _ = sock.read(&mut [0u8; 65536]);
                let reply = format!(
                    "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = sock.write_all(reply.as_bytes());
            }
        });
        let dir = scratch();
        std::fs::create_dir_all(dir.join("projects")).unwrap();
        let path = dir.join("runner.json");
        std::fs::write(&path, json!({"url": format!("http://127.0.0.1:{port}"), "token": "t", "runner_id": "r1", "projects_dir": dir.join("projects")}).to_string()).unwrap();
        let config = crate::config::Config::load(&path).unwrap();
        let client = crate::client::Client::new(&config.url(), &config.token(), 5, 0).unwrap();
        let runner = Runner::new(
            config,
            client,
            crate::state::State::open(&dir.join("state")).unwrap(),
        );
        let logins = dir.join("claude-logins");
        let pending = pending_path(
            &logins,
            &json!({"subscription": "sub-403", "lease": "lease-1"}),
        )
        .unwrap();
        let value = login("sk-ant-oat01-new-synthetic", "r2").to_string();
        keep(
            &pending,
            &json!({"lease": "lease-1", "revision": 2, "state": "succeeded", "value": value})
                .to_string(),
        )
        .unwrap();
        assert!(!flush(&runner, &logins).await.unwrap());
        assert!(pending.exists(), "the proxy refused it");
        assert!(!flush(&runner, &logins).await.unwrap());
        assert!(pending.exists(), "this computer's own sign-in was refused");
        assert!(flush(&runner, &logins).await.unwrap());
        assert!(!pending.exists(), "the server answered about the plan");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_kept_refresh_is_whole_and_private() {
        use std::os::unix::fs::PermissionsExt;
        let dir = std::env::temp_dir().join(format!(
            "tico-claude-login-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let path =
            pending_path(&dir, &json!({"subscription": "sub-1", "lease": "lease-1"})).unwrap();
        keep(&path, "{\"lease\":\"lease-1\"}").unwrap();
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "{\"lease\":\"lease-1\"}"
        );
        assert_eq!(
            std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert!(pending_path(&dir, &json!({"subscription": "../x", "lease": "l"})).is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
