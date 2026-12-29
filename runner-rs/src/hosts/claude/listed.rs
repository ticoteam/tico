//! The models Claude Code offers its signed-in account, from its stream-json `initialize` answer
//! (`response.response.models`, what the Agent SDK's `supportedModels()` reads). The request is the only input: no
//! message goes in, so no model turn runs, and Claude Code exits once its input ends. Readiness reports them as the
//! claude row's `listed_models` (manifest `model_report = "initialize"`, backend/harness_models.py).

use std::collections::HashMap;
use std::path::Path;
use std::process::Stdio;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;

use crate::env::Env;

/// How long a login's list stands before readiness asks again: a plan change can add or take away models.
const READ_EVERY: Duration = Duration::from_secs(3600);
/// How long Claude Code has to start and answer (as for its version, super::VERSION_WAIT).
const WAIT: Duration = Duration::from_secs(20);
/// The most models a readiness row lists (backend/models.py RuntimeReadiness.listed_models); more sends none.
const MAX_LISTED: usize = 100;
const REQUEST_ID: &str = "tico-models";

/// The models in an `initialize` answer (`{"models": [{value, resolvedModel, displayName, supportedEffortLevels,
/// overflow, ...}]}`) as `{slug, efforts, default_effort, display_name}` rows, one per model:
/// - the slug is `resolvedModel`, so an alias (`opus`, `default`) is the model it runs; a dated id
///   (`claude-haiku-4-5-20251001`) is its undated row in super::MODELS when there is one;
/// - the efforts are `supportedEffortLevels` that a turn can pass (super::EFFORTS), in Claude Code's order; none for a
///   model that lists none, which leaves the server's table to say;
/// - the name is the first `displayName` not on the `default` alias ("Default (recommended)");
/// - `legacy: true` when every entry for it is in Claude Code's overflow list (older models): the server leaves it out
///   of its pickers and still saves and runs it.
///
/// No default effort: Claude Code names none, so the server's table keeps its own.
pub fn parse(answer: &Value) -> Vec<Value> {
    // (slug, efforts, name, legacy), in first-seen order.
    let mut rows: Vec<(String, Vec<String>, Option<String>, bool)> = vec![];
    for m in answer["models"].as_array().into_iter().flatten() {
        let Some(slug) = m["resolvedModel"].as_str().map(str::trim).map(undated) else {
            continue;
        };
        let valid = !slug.is_empty()
            && slug.len() <= 80
            && slug.starts_with(|c: char| c.is_ascii_lowercase() || c.is_ascii_digit())
            && slug
                .chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '.');
        if !valid {
            continue;
        }
        let efforts: Vec<String> = m["supportedEffortLevels"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .filter(|e| super::EFFORTS.contains(e))
            .map(String::from)
            .collect();
        let name = m["displayName"]
            .as_str()
            .map(str::trim)
            .filter(|n| !n.is_empty() && n.chars().count() <= 80 && m["value"] != "default")
            .map(String::from);
        let legacy = m["overflow"] == true;
        match rows.iter_mut().find(|r| r.0 == slug) {
            Some(row) => {
                for e in efforts {
                    if !row.1.contains(&e) {
                        row.1.push(e);
                    }
                }
                row.2 = row.2.take().or(name);
                row.3 = row.3 && legacy;
            }
            None => rows.push((slug, efforts, name, legacy)),
        }
    }
    if rows.len() > MAX_LISTED {
        return vec![];
    }
    rows.into_iter()
        .map(|(slug, efforts, name, legacy)| {
            let mut row = json!({"slug": slug, "efforts": efforts, "default_effort": null, "display_name": name});
            if legacy {
                row["legacy"] = json!(true);
            }
            row
        })
        .collect()
}

/// `id` without a `-YYYYMMDD` date when super::MODELS has the undated id, else `id` as it is.
fn undated(id: &str) -> String {
    match id.rsplit_once('-') {
        Some((base, date))
            if date.len() == 8
                && date.chars().all(|c| c.is_ascii_digit())
                && super::MODELS.iter().any(|(slug, _)| *slug == base) =>
        {
            base.to_string()
        }
        _ => id.to_string(),
    }
}

/// (executable, login, version).
type Key = (String, String, String);
/// Per Key: when it was last asked, and the last list it gave.
type Kept = Mutex<HashMap<Key, (Instant, Vec<Value>)>>;

fn kept() -> &'static Kept {
    static K: OnceLock<Kept> = OnceLock::new();
    K.get_or_init(Default::default)
}

/// The models the Claude Code at `exe` offers `login` ("" is the computer's own) at `version`, asked at most once each
/// READ_EVERY: an ask that fails or lists none keeps the last list, and is not retried before then. `as_runner` asks
/// as the runner itself rather than the bot user (`read`).
pub async fn listed(
    exe: &Path,
    login: &str,
    version: &str,
    env: Option<&Env>,
    as_runner: bool,
) -> Vec<Value> {
    let key = (
        exe.display().to_string(),
        login.to_string(),
        version.to_string(),
    );
    let last = kept().lock().unwrap().get(&key).cloned();
    if let Some((_, rows)) = last.as_ref().filter(|(at, _)| at.elapsed() < READ_EVERY) {
        return rows.clone();
    }
    let rows = read(exe, env, as_runner)
        .await
        .filter(|rows| !rows.is_empty())
        .or(last.map(|(_, rows)| rows))
        .unwrap_or_default();
    kept()
        .lock()
        .unwrap()
        .insert(key, (Instant::now(), rows.clone()));
    rows
}

/// A login that signed out: its list goes, so the next sign-in (perhaps another account) is asked at once.
pub fn forget(login: &str) {
    kept().lock().unwrap().retain(|(_, l, _), _| l != login);
}

/// One `initialize` on a fresh `claude -p` in `env`, in an empty directory of its own with only the project's settings
/// (there are none), no hooks and no MCP servers, as the bot user, saving no session. None when it gave no answer in
/// time, exited with an error, or the computer manages Claude Code (`managed`). `as_runner`: as the runner itself,
/// for an `env` that holds a company plan's own access token, which no bot's process may read (claude_login.rs).
pub async fn read(exe: &Path, env: Option<&Env>, as_runner: bool) -> Option<Vec<Value>> {
    use std::os::unix::fs::DirBuilderExt;
    if managed(env) {
        return None;
    }
    let dir = std::env::temp_dir().join(format!(
        "{}{}",
        crate::temp_names::CLAUDE_MODELS,
        uuid::Uuid::new_v4()
    ));
    if as_runner {
        std::fs::DirBuilder::new().mode(0o700).create(&dir).ok()?;
    } else {
        crate::isolation::mkdir(&dir, 0o700).ok()?;
    }
    let answer = ask(exe, env, &dir, as_runner).await;
    let _ = std::fs::remove_dir_all(&dir);
    answer
}

/// Whether the computer manages Claude Code: managed settings may hold hooks that no flag turns off, and a
/// managed-mcp.json makes Claude refuse `--strict-mcp-config` (ClaudeHost::argv). There nothing asks, and the server's
/// table stands.
fn managed(env: Option<&Env>) -> bool {
    let var = |k: &str| match env {
        Some(env) => env.get(k).cloned(),
        None => std::env::var(k).ok(),
    };
    let config_home = var("CLAUDE_CONFIG_DIR")
        .filter(|d| !d.is_empty())
        .map(std::path::PathBuf::from)
        .or_else(|| var("HOME").map(|h| Path::new(&h).join(".claude")));
    let dir = super::managed_dir();
    [
        "managed-settings.json",
        "managed-settings.d",
        "managed-mcp.json",
    ]
    .iter()
    .any(|f| dir.join(f).exists())
        || config_home.is_some_and(|h| h.join("remote-settings.json").exists())
}

async fn ask(exe: &Path, env: Option<&Env>, dir: &Path, as_runner: bool) -> Option<Vec<Value>> {
    let mut cmd = if as_runner {
        tokio::process::Command::new(exe)
    } else {
        crate::isolation::command(exe)
    };
    cmd.args([
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--setting-sources",
        "project,local",
        "--no-session-persistence",
        "--strict-mcp-config",
        // A SessionStart hook runs on this start too (2.1.353), as a turn's would; a turn passes the same.
        "--settings",
        "{\"disableAllHooks\":true}",
    ]);
    cmd.current_dir(dir)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        // Its own process group, so a timeout stops whatever it started as well.
        .process_group(0)
        .kill_on_drop(true);
    if let Some(env) = env {
        cmd.env_clear().envs(env);
    }
    let mut child = cmd.spawn().ok()?;
    let group = child.id()? as i32;
    let talk = async {
        let mut stdin = child.stdin.take()?;
        let stdout = child.stdout.take()?;
        let request = json!({"type": "control_request", "request_id": REQUEST_ID, "request": {"subtype": "initialize"}});
        stdin
            .write_all((request.to_string() + "\n").as_bytes())
            .await
            .ok()?;
        // The input ends here: Claude Code answers the request, then exits.
        drop(stdin);
        // Read to the end, so nothing it writes after the answer meets a closed pipe.
        let mut lines = crate::lines::lines(stdout);
        let mut answer = None;
        while let Ok(Some(line)) = lines.next_line().await {
            let Ok(msg) = serde_json::from_str::<Value>(&line) else {
                continue;
            };
            if answer.is_none()
                && msg["type"] == "control_response"
                && msg["response"]["request_id"] == REQUEST_ID
            {
                answer = Some(parse(&msg["response"]["response"]));
            }
        }
        // An answer counts only from a Claude Code that then exits cleanly.
        let status = child.wait().await.ok()?;
        answer.filter(|_| status.success())
    };
    match tokio::time::timeout(WAIT, talk).await {
        Ok(answer) => answer,
        Err(_) => {
            // SAFETY: a plain signal to the process group started above, whose leader is not yet reaped.
            unsafe { libc::killpg(group, libc::SIGKILL) };
            let _ = child.wait().await;
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// What Claude Code 2.1.353 answers (trimmed): aliases, a dated id, overflow models, one with no efforts.
    fn answer() -> Value {
        json!({"models": [
            {"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default (recommended)",
             "supportsEffort": true, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
            {"value": "opus", "resolvedModel": "claude-opus-5-5", "displayName": "Opus 5.5",
             "supportsEffort": true, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
            {"value": "claude-fable-5-2", "resolvedModel": "claude-fable-5-2", "displayName": "Fable 5.2",
             "supportsEffort": true, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
            {"value": "claude-fable-5-1", "resolvedModel": "claude-fable-5-1", "displayName": "Fable 5.1",
             "overflow": true, "supportsEffort": true, "supportedEffortLevels": ["low", "high", "ultra"]},
            {"value": "claude-haiku-4-5-20251001", "resolvedModel": "claude-haiku-4-5-20251001",
             "displayName": "Haiku 4.5", "overflow": true, "supportsThinkingOff": true},
            {"value": "claude-opus-4-6", "resolvedModel": "claude-opus-4-6", "displayName": "Opus 4.6",
             "overflow": true, "supportedEffortLevels": ["low", "medium", "high", "max"]},
            {"value": "claude-next-20260101", "resolvedModel": "claude-next-20260101", "displayName": "Next"},
            {"value": "bedrock", "resolvedModel": "us.anthropic.claude-opus-5-5-v1:0", "displayName": "Bedrock"},
            {"value": "sonnet", "displayName": "Sonnet"}
        ]})
    }

    #[test]
    fn the_initialize_answer_lists_each_model_once_by_its_real_id() {
        assert_eq!(
            parse(&answer()),
            vec![
                json!({"slug": "claude-opus-5-5", "efforts": ["low", "medium", "high", "xhigh", "max"],
                       "default_effort": null, "display_name": "Opus 5.5"}),
                json!({"slug": "claude-fable-5-2", "efforts": ["low", "medium", "high", "xhigh", "max"],
                       "default_effort": null, "display_name": "Fable 5.2"}),
                json!({"slug": "claude-fable-5-1", "efforts": ["low", "high"], "default_effort": null,
                       "display_name": "Fable 5.1", "legacy": true}),
                json!({"slug": "claude-haiku-4-5", "efforts": [], "default_effort": null,
                       "display_name": "Haiku 4.5", "legacy": true}),
                json!({"slug": "claude-opus-4-6", "efforts": ["low", "medium", "high", "max"],
                       "default_effort": null, "display_name": "Opus 4.6", "legacy": true}),
                json!({"slug": "claude-next-20260101", "efforts": [], "default_effort": null,
                       "display_name": "Next"}),
            ]
        );
    }

    #[test]
    fn an_alias_off_the_overflow_list_makes_its_model_current() {
        let answer = json!({"models": [
            {"value": "claude-opus-5", "resolvedModel": "claude-opus-5", "displayName": "Opus 5", "overflow": true},
            {"value": "opus", "resolvedModel": "claude-opus-5", "displayName": "Opus"}
        ]});
        assert_eq!(parse(&answer)[0].get("legacy"), None);
        assert_eq!(parse(&answer)[0]["display_name"], "Opus 5");
    }

    #[test]
    fn an_answer_without_models_or_past_the_cap_lists_none() {
        assert!(parse(&json!({"commands": []})).is_empty());
        let many: Vec<Value> = (0..=MAX_LISTED)
            .map(
                |i| json!({"value": format!("claude-{i}"), "resolvedModel": format!("claude-{i}")}),
            )
            .collect();
        assert!(
            parse(&json!({ "models": many })).is_empty(),
            "a cut list is none"
        );
    }

    /// A stand-in for Claude Code that answers the request it reads, then exits with `rest` (shell), as 2.1.353 does
    /// with `exit 0`. It writes its argv to `args`.
    fn fake(root: &Path, name: &str, rest: &str) -> std::path::PathBuf {
        let exe = root.join(name);
        let script = format!(
            "#!/bin/sh\necho \"$*\" > '{}'\nread -r line\ncase \"$line\" in *'\"initialize\"'*) ;; *) exit 3;; esac\n\
             echo '{{\"type\":\"system\",\"subtype\":\"hook\"}}'\n\
             echo '{{\"type\":\"control_response\",\"response\":{{\"subtype\":\"success\",\"request_id\":\"tico-models\",\
             \"response\":{{\"models\":[{{\"value\":\"opus\",\"resolvedModel\":\"claude-opus-5-5\",\"displayName\":\"Opus 5.5\",\
             \"supportedEffortLevels\":[\"high\"]}}]}}}}}}'\n{rest}\n",
            root.join("args").display()
        );
        crate::util::write_script(&exe, &script);
        exe
    }

    /// A computer with no managed settings, and an env whose home is `root`.
    fn unmanaged(root: &Path) -> Env {
        let managed = root.join("managed");
        std::fs::create_dir_all(&managed).unwrap();
        super::super::tests::MANAGED.with(|m| *m.borrow_mut() = Some(managed));
        Env::from([("HOME".to_string(), root.display().to_string())])
    }

    #[tokio::test]
    async fn the_request_alone_reads_the_list_and_claude_code_exits() {
        let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        std::fs::create_dir_all(&root).unwrap();
        let env = unmanaged(&root);
        // More input than the request, or an exit other than 0, gives no list.
        let exe = fake(&root, "claude", "read -r more && exit 4\nexit 0");
        let rows = read(&exe, Some(&env), false).await;
        let argv = std::fs::read_to_string(root.join("args")).unwrap_or_default();
        let failing = fake(&root, "failing", "exit 1");
        let failed = read(&failing, Some(&env), false).await;
        super::super::tests::MANAGED.with(|m| *m.borrow_mut() = None);
        let _ = std::fs::remove_dir_all(&root);
        assert_eq!(
            rows,
            Some(vec![
                json!({"slug": "claude-opus-5-5", "efforts": ["high"], "default_effort": null,
                             "display_name": "Opus 5.5"})
            ])
        );
        for flag in [
            "-p",
            "--input-format stream-json",
            "--no-session-persistence",
            "--setting-sources project,local",
            "--strict-mcp-config",
            "--settings {\"disableAllHooks\":true}",
        ] {
            assert!(argv.contains(flag), "{flag} in {argv}");
        }
        assert_eq!(failed, None, "an answer from a Claude Code that then fails");
    }

    /// Managed settings may hold hooks no flag turns off, and a managed-mcp.json refuses `--strict-mcp-config`.
    #[tokio::test]
    async fn a_computer_that_manages_claude_code_is_not_asked() {
        let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        std::fs::create_dir_all(&root).unwrap();
        let env = unmanaged(&root);
        let exe = fake(&root, "claude", "exit 0");
        let mut asked = vec![];
        for file in [
            "managed/managed-settings.json",
            "managed/managed-mcp.json",
            "managed/managed-settings.d",
            ".claude/remote-settings.json",
        ] {
            let path = root.join(file);
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(&path, "{}").unwrap();
            asked.push(read(&exe, Some(&env), false).await.is_some() || root.join("args").exists());
            std::fs::remove_file(&path).unwrap();
        }
        let after = read(&exe, Some(&env), false).await;
        super::super::tests::MANAGED.with(|m| *m.borrow_mut() = None);
        let _ = std::fs::remove_dir_all(&root);
        assert_eq!(asked, [false; 4]);
        assert!(after.is_some(), "asked once nothing manages it");
    }
}
