//! An Antigravity plan's usage, read after its turns (T3 Code's antigravityUsageLimits, Orca's antigravity-usage-response).
//!
//! `agy usage --json` (agy 1.5.22+) says how much of each quota window a Google account has left. It ignores
//! GEMINI_HOME and `--gemini-dir` and reads its sign-in under `$HOME/.gemini` only, so it never runs on a plan turn's
//! home: after a plan turn, while the turn still holds its home, the runner copies the plan's active sign-in into a
//! folder of its own (`model_subscriptions::agy_usage_home`: made as a plan's home is, 0700, the file 0600), runs
//! `agy usage` there as the bot user, as every model CLI runs, with that folder as HOME and without any other Google
//! sign-in, and removes the folder whatever happens (`Scratch`; one a stopped runner left goes at the next start,
//! `model_subscriptions::sweep`). A read that takes too long is stopped with every process it started before the
//! folder goes. Only the Gemini models' group counts: it is what Tico's turns spend. A disabled bucket is unmetered
//! and a reset of 1970 is no reset (Orca's). Each reading is kept as the turn's own rate limits are
//! (`profiles::remember_weekly`, origin `subscription`), so the next heartbeat gives the plan its real weekly and
//! 5-hour percents. At most one read runs at a time, each plan's at most every `READ_EVERY`.
//!
//! Never logs a token or what agy printed.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use crate::model_subscriptions::Delivered;

/// How often one plan's usage is read at most.
pub const READ_EVERY: Duration = Duration::from_secs(10 * 60);
/// T3 Code's probe timeout (a test's hung fake waits out two seconds).
const TIMEOUT: Duration = Duration::from_secs(if cfg!(test) { 2 } else { 30 });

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
        let (state, sid, aid) = (
            state_dir.to_path_buf(),
            d.id.clone(),
            attempt_id.to_string(),
        );
        tokio::spawn(async move {
            for reading in read(&state, &token).await {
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

/// A read's HOME (`model_subscriptions::agy_usage_home`), the sign-in copy in it: removed when this goes.
struct Scratch {
    state: PathBuf,
    home: PathBuf,
}

impl Scratch {
    fn new(state: &Path, token: &str) -> Result<Scratch, String> {
        let home = crate::model_subscriptions::agy_usage_home(state, token)?;
        Ok(Scratch {
            state: state.to_path_buf(),
            home,
        })
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        crate::model_subscriptions::remove_agy_usage(&self.state);
    }
}

/// Run `agy usage --json` on a copy of `token` and return its readings (`readings`); none when it cannot be read.
pub(crate) async fn read(state: &Path, token: &str) -> Vec<Value> {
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
    let Ok(scratch) = Scratch::new(state, token) else {
        crate::util::log("Antigravity plan usage: could not make the folder to read it in");
        return vec![];
    };
    // What a turn's environment starts from: the runner's settings only, never its own secrets.
    let env = usage_env(&crate::env::process_environment(), &scratch.home);
    let stdout = run(exe, &scratch.home, &env).await;
    drop(scratch);
    match stdout {
        Ok(out) => {
            let found = readings(&out);
            if found.is_empty() {
                // Signed out, too old for `usage`, or no Gemini quota: what it printed stays unsaid.
                crate::util::log("Antigravity plan usage: agy gave no usage reading");
            }
            found
        }
        Err(why) => {
            crate::util::log(&format!("Antigravity plan usage: {why}"));
            vec![]
        }
    }
}

/// `agy --log-file <home>/usage.log usage --json` in `home`, as the bot user, in a process group of its own: what it
/// printed, once it has exited. One that takes longer than `TIMEOUT` is stopped with everything it started.
async fn run(exe: PathBuf, home: &Path, env: &crate::env::Env) -> Result<String, &'static str> {
    use tokio::io::AsyncReadExt;
    let mut cmd = crate::isolation::command(exe);
    cmd.arg("--log-file")
        .arg(home.join("usage.log"))
        .args(["usage", "--json"])
        .env_clear()
        .envs(env)
        .current_dir(home)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .process_group(0)
        .kill_on_drop(true);
    let mut child = cmd.spawn().map_err(|_| "could not run agy")?;
    let pid = child.id();
    let mut stdout = child.stdout.take();
    let finished = tokio::time::timeout(TIMEOUT, async {
        let mut out = vec![];
        if let Some(pipe) = stdout.as_mut() {
            let _ = pipe.take(1 << 20).read_to_end(&mut out).await;
        }
        // Nothing it started outlives it, the sign-in in memory: its group goes before it is reaped, so its id is
        // still its own.
        if let Some(pid) = pid {
            // SAFETY: kill on the process group this read started (`process_group(0)`).
            unsafe { libc::kill(-(pid as i32), libc::SIGKILL) };
        }
        let _ = child.wait().await;
        out
    })
    .await;
    match finished {
        Ok(out) => Ok(String::from_utf8_lossy(&out).into_owned()),
        Err(_) => {
            if let Some(pid) = pid {
                // SAFETY: kill on the process group this read started (`process_group(0)`).
                unsafe { libc::kill(-(pid as i32), libc::SIGKILL) };
            }
            let _ = child.wait().await;
            Err("agy took too long")
        }
    }
}

/// The environment `agy usage` runs in, from the runner's settings (`env::process_environment`): a plan turn's
/// (`hosts::antigravity::acp_env`: no other Google sign-in, file token storage, no self-update, no browser), its HOME
/// the read's own folder and no GEMINI_HOME.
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

/// Convert `readings` into a `runner-subscription-refreshes/{id}/report` payload for an Antigravity plan.
/// Weekly (`plan`) and 5-hour (`five_hour`) windows are both reported when present; a null reset (for example 0% used
/// right after a reset when `agy` returns 1970 or omits `reset_time`) stays null so the server records the fresh quota.
pub(crate) fn plan_report(readings: &[Value], now: f64) -> Value {
    let pick = |minutes: u64, max_s: f64| -> Option<Value> {
        let w = readings
            .iter()
            .find(|r| r["window_minutes"] == json!(minutes))?;
        let used = w["used_percent"]
            .as_f64()
            .filter(|p| p.is_finite() && (0.0..=100.0).contains(p))?;
        let reset = match w["resets_at"].as_str() {
            None => Value::Null,
            Some(iso) => {
                let left = crate::util::parse_iso(iso) - now;
                if left > 0.0 && left <= max_s {
                    json!(iso)
                } else {
                    Value::Null
                }
            }
        };
        Some(json!({"used_percent": used, "resets_at": reset}))
    };
    let weekly = pick(10080, 8.0 * 86_400.0);
    let five_hour = pick(300, 6.0 * 3_600.0);
    if weekly.is_none() && five_hour.is_none() {
        return json!({"state": "failed"});
    }
    let mut out = json!({"state": "succeeded"});
    if let Some(plan) = weekly {
        out["plan"] = plan;
    }
    if let Some(five) = five_hour {
        out["five_hour"] = five;
    }
    out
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
        use crate::model_subscriptions::{AGY_TOKEN, AGY_UNIFIED_SESSION, AGY_UNIFIED_TOKEN};
        use std::os::unix::fs::PermissionsExt;
        let state =
            std::env::temp_dir().join(format!("agy-usage-test-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&state).unwrap();
        let reads = crate::isolation::bot_state(&state).join("agy-usage");
        // A folder an earlier read left behind is removed before the next.
        std::fs::create_dir_all(reads.join("left-behind/.gemini")).unwrap();
        let legacy = r#"{"token":"secret-legacy"}"#;
        let scratch = Scratch::new(&state, legacy).unwrap();
        assert!(!reads.join("left-behind").exists());
        assert!(scratch.home.starts_with(&reads));
        let file = scratch.home.join(".gemini").join(AGY_TOKEN);
        assert_eq!(std::fs::read_to_string(&file).unwrap(), legacy);
        assert_eq!(
            std::fs::metadata(&file).unwrap().permissions().mode() & 0o777,
            0o600
        );
        let dir = scratch.home.join(".gemini/antigravity-cli");
        assert_eq!(
            std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777,
            0o700
        );
        assert!(!scratch
            .home
            .join(".gemini")
            .join(AGY_UNIFIED_SESSION)
            .exists());
        drop(scratch);
        assert!(!reads.exists());

        let unified = r#"{"unified":true,"token":"secret-unified"}"#;
        let scratch = Scratch::new(&state, unified).unwrap();
        let agy = scratch.home.join(".gemini");
        assert_eq!(
            std::fs::read_to_string(agy.join(AGY_UNIFIED_TOKEN)).unwrap(),
            unified
        );
        assert!(agy.join(AGY_UNIFIED_SESSION).is_file());
        assert!(!agy.join(AGY_TOKEN).exists());
        drop(scratch);
        assert!(!reads.exists());
        let _ = std::fs::remove_dir_all(&state);
    }

    #[tokio::test]
    async fn a_read_that_takes_too_long_is_stopped_with_what_it_started() {
        // `agy` that starts a child and hangs: both are stopped, and the read says so.
        let dir =
            std::env::temp_dir().join(format!("agy-usage-slow-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let fake = dir.join("agy");
        let marker = dir.join("child.pid");
        std::fs::write(
            &fake,
            format!(
                "#!/bin/sh\nsleep 600 &\necho $! > {}\nsleep 600\n",
                marker.display()
            ),
        )
        .unwrap();
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&fake, std::fs::Permissions::from_mode(0o755)).unwrap();
        let env: crate::env::Env = [("PATH".to_string(), "/usr/bin:/bin".to_string())].into();
        assert_eq!(run(fake, &dir, &env).await, Err("agy took too long"));
        let child: i32 = std::fs::read_to_string(&marker)
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let gone = || {
            // SAFETY: signal 0 only asks whether the process is there; a zombie waiting for init is gone too.
            let alive = unsafe { libc::kill(child, 0) } == 0;
            !alive
                || std::fs::read_to_string(format!("/proc/{child}/stat"))
                    .is_ok_and(|s| s.contains(") Z "))
        };
        let mut stopped = false;
        for _ in 0..100 {
            if gone() {
                stopped = true;
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert!(stopped, "the child agy started is stopped too");
        let _ = std::fs::remove_dir_all(&dir);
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

    #[test]
    fn plan_report_formats_weekly_and_five_hour_windows_and_allows_post_reset_null() {
        let now = crate::util::parse_iso("2026-12-18T12:00:00Z");
        let spent = plan_report(&readings(SPENT), now);
        assert_eq!(spent["state"], "succeeded");
        assert_eq!(spent["plan"]["used_percent"], 100.0);
        assert_eq!(spent["plan"]["resets_at"], "2026-12-20T04:23:05Z");
        assert!(spent.get("five_hour").is_none());

        let reset = r#"{"status":"SUCCESS","command":{"name":"usage","data":{"groups":[{"name":"Gemini Models","buckets":[
            {"id":"gemini-weekly","window":"weekly","remaining_fraction":1,"reset_time":"1970-01-01T00:00:00Z"},
            {"id":"gemini-5h","window":"5h","remaining_fraction":0.8,"reset_time":"2026-12-18T15:00:00Z"}]}]}}}"#
            .replace('\n', "");
        let got = plan_report(&readings(&reset), now);
        assert_eq!(got["state"], "succeeded");
        assert_eq!(got["plan"], json!({"used_percent": 0.0, "resets_at": null}));
        assert_eq!(
            got["five_hour"],
            json!({"used_percent": 20.0, "resets_at": "2026-12-18T15:00:00Z"})
        );

        assert_eq!(plan_report(&[], now)["state"], "failed");
    }
}
