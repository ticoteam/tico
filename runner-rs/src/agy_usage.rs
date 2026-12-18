//! An Antigravity plan's usage, read after its turns (T3 Code's antigravityUsageLimits, Orca's antigravity-usage-response).
//!
//! `agy usage --json` (agy 1.5.22+) says how much of each quota window a Google account has left. It ignores
//! GEMINI_HOME and `--gemini-dir` and reads its sign-in under `$HOME/.gemini` only, so it never runs on a plan turn's
//! home: after a plan turn, while the turn still holds its home, the runner copies the plan's active sign-in into a
//! folder of its own private state (0700, the file 0600), runs `agy usage` there as itself with that folder as HOME and
//! without any other Google sign-in, and removes the folder whatever happens (`Scratch`; a folder a crash left is
//! removed before the next read). Only the Gemini models' group counts: it is what Tico's turns spend. A disabled
//! bucket is unmetered and a reset of 1970 is no reset (Orca's). Each reading is kept as the turn's own rate limits are
//! (`profiles::remember_weekly`, origin `subscription`), so the next heartbeat gives the plan its real weekly and
//! 5-hour percents. At most one read runs at a time, each plan's at most every `READ_EVERY`.
//!
//! Never logs a token or what agy printed.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::model_subscriptions::{
    agy_is_unified, Delivered, AGY_TOKEN, AGY_UNIFIED_SESSION, AGY_UNIFIED_TOKEN,
};

/// How often one plan's usage is read at most.
pub const READ_EVERY: Duration = Duration::from_secs(10 * 60);
/// T3 Code's probe timeout.
const TIMEOUT: Duration = Duration::from_secs(30);
/// The folder in the runner's state each read's HOME is made in.
const FOLDER: &str = "agy-usage";

/// After a plan turn, while it still holds its homes (before `model_subscriptions::finish`): read the usage of each
/// Antigravity plan it ran on that is due, in the background. The turn waits for none of it.
pub fn after_turn(state_dir: &Path, delivered: &[Delivered], attempt_id: &str) {
    for d in delivered {
        if d.runtime != "antigravity" || !d.held || d.id.is_empty() {
            continue;
        }
        let Some(home) = d.home.as_deref() else {
            continue;
        };
        // The sign-in as agy left it (it may have refreshed its access token), else as the turn was handed it.
        let token = crate::model_subscriptions::read_agy_login(home)
            .filter(|t| !t.trim().is_empty())
            .unwrap_or_else(|| d.written.clone());
        if token.trim().is_empty() || !due(&d.id, Instant::now()) {
            continue;
        }
        let (root, sid, aid) = (state_dir.join(FOLDER), d.id.clone(), attempt_id.to_string());
        tokio::spawn(async move {
            for reading in read(&root, &token).await {
                let mut event = reading;
                event["origin"] = json!("subscription");
                event["subscription_id"] = json!(sid);
                event["attempt_id"] = json!(aid);
                crate::profiles::remember_weekly("", "antigravity", &event);
            }
        });
    }
}

/// Whether plan `sid`'s usage may be read now; a yes holds off its next read for `READ_EVERY`, whatever the read finds.
fn due(sid: &str, now: Instant) -> bool {
    static LAST: OnceLock<Mutex<HashMap<String, Instant>>> = OnceLock::new();
    let mut last = LAST.get_or_init(Default::default).lock().unwrap();
    last.retain(|_, at| now.saturating_duration_since(*at) < READ_EVERY);
    if last.contains_key(sid) {
        return false;
    }
    last.insert(sid.to_string(), now);
    true
}

/// A read's HOME: removed, with the sign-in copied into it, when it goes out of scope.
struct Scratch(PathBuf);

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// Make a read's HOME under `root` holding `token` where `agy` looks for it under file token storage. Every folder a
/// read before left (a crash) goes first: only one read runs at a time.
fn scratch(root: &Path, token: &str) -> std::io::Result<Scratch> {
    use std::io::Write;
    use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
    let _ = std::fs::remove_dir_all(root);
    let home = root.join(uuid::Uuid::new_v4().simple().to_string());
    let made = Scratch(home.clone());
    let agy = home.join(".gemini");
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(agy.join("antigravity-cli"))?;
    let unified = agy_is_unified(token);
    let file = agy.join(if unified {
        AGY_UNIFIED_TOKEN
    } else {
        AGY_TOKEN
    });
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(file)?;
    f.write_all(token.as_bytes())?;
    if unified {
        std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(agy.join(AGY_UNIFIED_SESSION))?;
    }
    Ok(made)
}

/// Run `agy usage --json` on a copy of `token` and return its readings (`readings`); none when it cannot be read.
async fn read(root: &Path, token: &str) -> Vec<Value> {
    static ONE: OnceLock<tokio::sync::Mutex<()>> = OnceLock::new();
    let _one = ONE.get_or_init(Default::default).lock().await;
    // A test's plan turn never runs the computer's own agy.
    if cfg!(test) {
        return vec![];
    }
    let path = std::env::var("PATH").unwrap_or_default();
    let Some(exe) = crate::env::which(&crate::harness_tools::executable_for("antigravity"), &path)
    else {
        return vec![];
    };
    let home = match scratch(root, token) {
        Ok(home) => home,
        Err(_) => {
            crate::util::log("Antigravity plan usage: could not make the folder to read it in");
            return vec![];
        }
    };
    let process: crate::env::Env = std::env::vars().collect();
    let env = usage_env(&process, &home.0);
    let mut cmd = tokio::process::Command::new(exe);
    cmd.arg("--log-file")
        .arg(home.0.join("usage.log"))
        .args(["usage", "--json"])
        .env_clear()
        .envs(&env)
        .current_dir(&home.0)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .kill_on_drop(true);
    let out = tokio::time::timeout(TIMEOUT, cmd.output()).await;
    drop(home);
    match out {
        Ok(Ok(out)) => {
            let found = readings(&String::from_utf8_lossy(&out.stdout));
            if found.is_empty() {
                // Signed out, too old for `usage`, or no Gemini quota: what it printed stays unsaid.
                crate::util::log("Antigravity plan usage: agy gave no usage reading");
            }
            found
        }
        Ok(Err(_)) => {
            crate::util::log("Antigravity plan usage: could not run agy");
            vec![]
        }
        Err(_) => {
            crate::util::log("Antigravity plan usage: agy took too long");
            vec![]
        }
    }
}

/// The environment `agy usage` runs in: a plan turn's (`hosts::antigravity::acp_env`: no other Google sign-in, file
/// token storage, no self-update, no browser), its HOME the read's own folder and no GEMINI_HOME.
fn usage_env(process: &crate::env::Env, home: &Path) -> crate::env::Env {
    let home = home.display().to_string();
    let mut env = crate::hosts::antigravity::acp_env(process, &home, true);
    env.remove("GEMINI_HOME");
    env.insert("HOME".into(), home.clone());
    env.insert("USERPROFILE".into(), home);
    env
}

/// The Gemini models' windows in what `agy usage --json` printed, as `profiles::remember_weekly` takes a turn's rate
/// limits: `window_minutes` 10080 (weekly) or 300 (5h), `used_percent` (1 - remaining_fraction, the most used bucket of
/// a window) and `resets_at` (none for a reset of 1970). The envelope is the line that is one JSON object with status
/// SUCCESS for the `usage` command; log lines around it are passed over. A disabled (unmetered) bucket, another group
/// (Claude and GPT) and a window of another length are left out.
pub fn readings(stdout: &str) -> Vec<Value> {
    let Some(data) = stdout.lines().find_map(|line| {
        let line = line.trim();
        if !line.starts_with('{') {
            return None;
        }
        let v: Value = serde_json::from_str(line).ok()?;
        (v["status"] == "SUCCESS" && v["command"]["name"] == "usage")
            .then(|| v["command"]["data"].clone())
    }) else {
        return vec![];
    };
    let mut windows: Vec<(u64, f64, Value)> = vec![];
    for group in data["groups"].as_array().into_iter().flatten() {
        let gemini = group["name"]
            .as_str()
            .is_some_and(|n| n.trim().to_ascii_lowercase().starts_with("gemini"));
        for bucket in group["buckets"].as_array().into_iter().flatten() {
            let ours = gemini
                || bucket["id"]
                    .as_str()
                    .is_some_and(|id| id.starts_with("gemini-"));
            if !ours || bucket["disabled"] == true {
                continue;
            }
            let minutes = match bucket["window"].as_str() {
                Some("weekly") => 10080,
                Some("5h") => 300,
                _ => continue,
            };
            let Some(left) = bucket["remaining_fraction"]
                .as_f64()
                .filter(|f| f.is_finite() && (0.0..=1.0).contains(f))
            else {
                continue;
            };
            let used = ((1.0 - left) * 100.0).round().clamp(0.0, 100.0);
            let reset = bucket["reset_time"]
                .as_str()
                .filter(|r| crate::util::parse_iso(r) > 0.0)
                .map_or(Value::Null, |r| json!(r));
            match windows.iter_mut().find(|(m, _, _)| *m == minutes) {
                Some(w) if w.1 >= used => {}
                Some(w) => *w = (minutes, used, reset),
                None => windows.push((minutes, used, reset)),
            }
        }
    }
    windows
        .into_iter()
        .map(|(minutes, used, reset)| {
            json!({"window_minutes": minutes, "used_percent": used, "resets_at": reset})
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// What agy 1.6 printed for a plan that spent its Gemini week (Tico Team #7931), a log line before it.
    const SPENT: &str = r#"I1218 10:00:00.000000 12345 log.go:1] starting
{"status":"SUCCESS","command":{"name":"usage","data":{"description":"Google AI Pro","groups":[{"name":"Gemini Models","buckets":[{"id":"gemini-weekly","name":"Weekly Limit Remaining","window":"weekly","remaining_fraction":0,"reset_time":"2026-12-20T04:23:05Z","disabled":false},{"id":"gemini-5h","name":"5-Hour Limit Remaining","window":"5h","remaining_fraction":1,"reset_time":"1970-01-01T00:00:00Z","disabled":true}]},{"name":"Claude and GPT Models","buckets":[{"id":"3p-weekly","name":"Weekly Limit Remaining","window":"weekly","remaining_fraction":1,"reset_time":"1970-01-01T00:00:00Z","disabled":false},{"id":"3p-5h","name":"5-Hour Limit Remaining","window":"5h","remaining_fraction":0.25,"reset_time":"2026-12-18T15:00:00Z","disabled":false}]}]}}}
"#;

    #[test]
    fn a_spent_gemini_week_is_read_and_the_other_group_and_disabled_buckets_are_not() {
        assert_eq!(
            readings(SPENT),
            vec![
                json!({"window_minutes": 10080, "used_percent": 100.0, "resets_at": "2026-12-20T04:23:05Z"})
            ]
        );
    }

    #[test]
    fn a_window_not_started_has_no_reset_and_the_most_used_bucket_counts() {
        let out = r#"{"status":"SUCCESS","command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":[
            {"id":"gemini-5h","window":"5h","remaining_fraction":1,"reset_time":"1970-01-01T00:00:00Z"},
            {"id":"gemini-weekly","window":"weekly","remaining_fraction":0.64,"reset_time":"2026-12-24T00:00:00Z"},
            {"id":"gemini-weekly-pro","window":"weekly","remaining_fraction":0.3,"reset_time":"2026-12-23T00:00:00Z"}]}]}}}"#
            .replace('\n', "");
        assert_eq!(
            readings(&out),
            vec![
                json!({"window_minutes": 300, "used_percent": 0.0, "resets_at": null}),
                json!({"window_minutes": 10080, "used_percent": 70.0, "resets_at": "2026-12-23T00:00:00Z"}),
            ]
        );
        // Each is a reading `remember_weekly` takes as it is.
        for r in readings(&out) {
            assert!(r["used_percent"]
                .as_f64()
                .is_some_and(|p| (0.0..=100.0).contains(&p)));
        }
    }

    #[test]
    fn nothing_is_read_from_an_error_another_command_or_a_bad_fraction() {
        for out in [
            "Error: Please sign in to view account usage.",
            r#"{"status":"ERROR","error":"Please sign in to view account usage."}"#,
            r#"{"status":"SUCCESS","command":{"name":"models","data":{"groups":[{"name":"Gemini Models","buckets":[{"id":"gemini-weekly","window":"weekly","remaining_fraction":0.5}]}]}}}"#,
            r#"{"status":"SUCCESS","command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":[{"id":"gemini-weekly","window":"weekly","remaining_fraction":1.5},{"id":"gemini-5h","window":"5h","remaining_fraction":"0.5"},{"id":"gemini-day","window":"daily","remaining_fraction":0.5}]}]}}}"#,
            "",
        ] {
            assert_eq!(readings(out), Vec::<Value>::new(), "{out}");
        }
    }

    #[test]
    fn each_plan_is_read_at_most_once_in_ten_minutes() {
        let t = Instant::now();
        assert!(due("plan-due-a", t));
        assert!(!due("plan-due-a", t + Duration::from_secs(60)));
        assert!(due("plan-due-b", t + Duration::from_secs(60)));
        assert!(due("plan-due-a", t + READ_EVERY));
    }

    #[test]
    fn the_read_home_holds_a_private_copy_of_the_sign_in_and_goes_with_it() {
        use std::os::unix::fs::PermissionsExt;
        let root =
            std::env::temp_dir().join(format!("agy-usage-test-{}", uuid::Uuid::new_v4().simple()));
        // A folder an earlier read left behind is removed before the next.
        std::fs::create_dir_all(root.join("left-behind/.gemini")).unwrap();
        let legacy = r#"{"token":"secret-legacy"}"#;
        let home = scratch(&root, legacy).unwrap();
        assert!(!root.join("left-behind").exists());
        let file = home.0.join(".gemini").join(AGY_TOKEN);
        assert_eq!(std::fs::read_to_string(&file).unwrap(), legacy);
        assert_eq!(
            std::fs::metadata(&file).unwrap().permissions().mode() & 0o777,
            0o600
        );
        let dir = home.0.join(".gemini/antigravity-cli");
        assert_eq!(
            std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777,
            0o700
        );
        assert!(!home.0.join(".gemini").join(AGY_UNIFIED_SESSION).exists());
        let made = home.0.clone();
        drop(home);
        assert!(!made.exists());

        let unified = r#"{"unified":true,"token":"secret-unified"}"#;
        let home = scratch(&root, unified).unwrap();
        let agy = home.0.join(".gemini");
        assert_eq!(
            std::fs::read_to_string(agy.join(AGY_UNIFIED_TOKEN)).unwrap(),
            unified
        );
        assert!(agy.join(AGY_UNIFIED_SESSION).is_file());
        assert!(!agy.join(AGY_TOKEN).exists());
        let made = home.0.clone();
        drop(home);
        assert!(!made.exists());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn agy_usage_runs_with_the_read_home_and_no_other_google_sign_in() {
        let process: crate::env::Env = [
            ("PATH", "/usr/bin"),
            ("HOME", "/Users/someone"),
            ("GEMINI_HOME", "/Users/someone/.gemini"),
            ("GOOGLE_APPLICATION_CREDENTIALS", "/Users/someone/adc.json"),
            ("GEMINI_API_KEY", "key"),
        ]
        .into_iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
        let env = usage_env(&process, Path::new("/state/agy-usage/x"));
        assert_eq!(env["HOME"], "/state/agy-usage/x");
        assert_eq!(env["USERPROFILE"], "/state/agy-usage/x");
        assert_eq!(env["PATH"], "/usr/bin");
        assert_eq!(env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"], "1");
        assert_eq!(env["AGY_CLI_DISABLE_AUTO_UPDATE"], "true");
        for gone in [
            "GEMINI_HOME",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GEMINI_API_KEY",
        ] {
            assert!(!env.contains_key(gone), "{gone}");
        }
    }
}
