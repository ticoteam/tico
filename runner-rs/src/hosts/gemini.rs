//! The Gemini CLI's own glue. Its turns run on the generic ACP host (hosts/acp_host.rs) from
//! `runner-rs/harnesses/gemini-cli.toml`'s `[acp]` table, `gemini --acp`, one agent per bot. What stays here is what
//! the CLI reads from outside ACP: a home of the bot's own (`GEMINI_CLI_HOME`, its settings file rewritten before each
//! thread), which keeps the bot's sessions and API-key sign-in apart from the operator's own Gemini login, and the
//! GEMINI_API_KEY grant every bot on it needs. hosts/mod.rs reaches it through `prepare_agent` and `bot_key_sign_in`.

use std::path::Path;
use std::sync::{Mutex, OnceLock};

use serde_json::{json, Map, Value};

use super::Settings;
use crate::env::Env;
use crate::util::text_of;

/// Where the host's saved Gemini memory goes, in its home's `.gemini`, once no turn reads it (set_aside_memory).
pub const MEMORY_UNREAD: &str = "GEMINI.unread.md";

/// Gemini's thinking level for an effort: LOW, MEDIUM or HIGH, HIGH when unset or unknown.
pub fn effort_for(effort: Option<&str>) -> &'static str {
    match effort.unwrap_or_default().trim().to_lowercase().as_str() {
        "low" => "LOW",
        "medium" => "MEDIUM",
        _ => "HIGH",
    }
}

/// The settings file the CLI reads from this host's home: API-key auth, the effort's thinking level for the bot's
/// model, and no `save_memory` tool (it writes a GEMINI.md in this home, out of the owner's sight; a bot remembers in
/// its repository's memory/, Dev 301). The bot's MCP servers come in `session/new` (crate::mcp::acp_config).
pub fn settings_file(model: &str, effort: Option<&str>) -> Value {
    json!({
        "experimental": {"dynamicModelConfiguration": true},
        "tools": {"exclude": ["save_memory"]},
        "security": {"auth": {"selectedType": "gemini-api-key", "enforcedType": "gemini-api-key"}},
        "modelConfigs": {"customOverrides": [{
            "match": {"model": model},
            "modelConfig": {"generateContentConfig": {"thinkingConfig": {"thinkingLevel": effort_for(effort)}}},
        }]},
    })
}

/// Before the agent starts, and before each thread opens on it (hosts::prepare_agent): refuse a bot with no
/// GEMINI_API_KEY, write the settings file for `model` and the bot's effort into `home`, set aside any saved memory, and
/// point `env` at them. The file is named by its thinking level, so a new effort is a new environment and the generic
/// host restarts the agent for it, as the CLI reads its settings when it starts.
pub fn prepare_agent(
    home: &Path,
    model: &str,
    settings: &Settings,
    env: &mut Env,
) -> Result<(), String> {
    if env.get("GEMINI_API_KEY").is_none_or(|k| k.is_empty()) {
        return Err("Gemini API key is not configured for this bot".into());
    }
    if env.get("HOME").is_none_or(|h| h.is_empty()) {
        if let Ok(h) = std::env::var("HOME") {
            env.insert("HOME".into(), h);
        }
    }
    let effort = settings.effort.as_deref();
    let file = settings_path(home, model, effort);
    prepare_home(home, &file, &settings_file(model, effort))
        .map_err(|e| format!("could not write the Gemini settings: {e}"))?;
    env.insert("GEMINI_CLI_HOME".into(), home.display().to_string());
    env.insert(
        "GEMINI_CLI_SYSTEM_SETTINGS_PATH".into(),
        file.display().to_string(),
    );
    env.insert("GEMINI_CLI_TRUST_WORKSPACE".into(), "true".into());
    Ok(())
}

/// The settings file for a model and effort, in the bot's Gemini home. Its contents follow from its name, so writing
/// one for another thread never changes the file a running agent reads: a change is a new file, and the host restarts
/// the agent for it only once no turn runs.
pub fn settings_path(home: &Path, model: &str, effort: Option<&str>) -> std::path::PathBuf {
    let model: String = model
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || "._-".contains(c) {
                c
            } else {
                '_'
            }
        })
        .collect();
    home.join(format!(
        "settings-{model}-{}.json",
        effort_for(effort).to_lowercase()
    ))
}

/// The bot's Gemini home, private to it, with `contents` written to `file` in it at once.
fn prepare_home(home: &Path, file: &Path, contents: &Value) -> std::io::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
    std::fs::create_dir_all(home)?;
    if !std::fs::symlink_metadata(home)?.is_dir() {
        return Err(std::io::Error::other(
            "Gemini home must be a directory, not a symbolic link",
        ));
    }
    if crate::isolation::enabled() {
        // Keep existing CLI sessions in place; only this host-state branch is traversable.
        if let Some(parent) = home.parent() {
            if !std::fs::symlink_metadata(parent)?.is_dir() {
                return Err(std::io::Error::other(
                    "Gemini state parent must not be a symbolic link",
                ));
            }
            std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o711))?;
        }
        // The mode is set while the home is still the supervisor's, or from a turn before, already the bot user's
        // with it: the supervisor has no CAP_FOWNER, so it cannot change the mode of a folder the bot user owns.
        if std::fs::symlink_metadata(home)?.mode() & 0o777 != 0o700 {
            std::fs::set_permissions(home, std::fs::Permissions::from_mode(0o700))?;
        }
        crate::isolation::adopt_store(&[home.to_path_buf()]);
    } else {
        std::fs::set_permissions(home, std::fs::Permissions::from_mode(0o700))?;
    }
    set_aside_memory(home)?;
    let tmp = home.join(format!(".settings-{}.tmp", uuid::Uuid::new_v4().simple()));
    let written = (|| {
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)?;
        f.write_all((serde_json::to_string_pretty(contents).unwrap() + "\n").as_bytes())?;
        crate::isolation::chown_file(&f)?;
        std::fs::rename(&tmp, file)
    })();
    let _ = std::fs::remove_file(&tmp);
    written
}

/// The CLI loads `<home>/.gemini/GEMINI.md` into every prompt: the memory `save_memory` kept, out of the owner's sight.
/// Before each turn it moves to MEMORY_UNREAD beside it, added to what is there unless that already holds it (two
/// first turns at once set the same file aside). The CLI never loads that file, and no turn reads it.
pub fn set_aside_memory(home: &Path) -> std::io::Result<()> {
    // As the bot (crate::bot_files): the CLI writes `.gemini` as the bot, so a link there must reach nothing more.
    use crate::bot_files::{bot_read, bot_remove, bot_write};
    let dir = home.join(".gemini");
    let saved = dir.join("GEMINI.md");
    if let Some(text) = bot_read(&saved)?.filter(|t| !t.trim().is_empty()) {
        let unread = dir.join(MEMORY_UNREAD);
        let before = bot_read(&unread)?.unwrap_or_default();
        if !before.contains(text.trim()) {
            let joined = if before.trim().is_empty() {
                text
            } else {
                format!("{}\n\n{text}", before.trim_end())
            };
            bot_write(&unread, &joined)?;
        }
    }
    // A link is removed, never followed: what it names is not the bot's memory.
    if std::fs::symlink_metadata(&saved).is_ok() {
        bot_remove(&saved)?;
    }
    Ok(())
}

/// True when a bot's primary or fallback harness is the Gemini CLI, which needs GEMINI_API_KEY.
pub fn uses_gemini_cli(config: &Value) -> bool {
    let harness = text_of(&config["harness"]);
    let harness = if harness.is_empty() && config["runtime"] == "gemini" {
        "gemini".into()
    } else {
        harness
    };
    harness == "gemini"
        || (config["fallback"].is_object() && config["fallback"]["harness"] == "gemini")
}

fn credential_names() -> &'static Mutex<Map<String, Value>> {
    static N: OnceLock<Mutex<Map<String, Value>>> = OnceLock::new();
    N.get_or_init(|| Mutex::new(Map::new()))
}

/// The variable names of each bot's granted credentials (`GET runner-credential-grants` `bots`), read on each
/// full sync.
pub fn set_credential_names(bots: &Value) {
    *credential_names().lock().unwrap() = bots.as_object().cloned().unwrap_or_default();
}

/// The credential names each bot was granted, as the last `set_credential_names` read them: one snapshot per check.
pub fn grant_names() -> Map<String, Value> {
    credential_names().lock().unwrap().clone()
}

/// Whether `bot` was granted a credential named `key` (Pi's OPENROUTER_API_KEY, the Gemini CLI's GEMINI_API_KEY).
pub fn has_grant(bot: &str, key: &str) -> bool {
    has_grant_in(&credential_names().lock().unwrap(), bot, key)
}

/// `has_grant` over a snapshot from `grant_names`.
pub fn has_grant_in(names: &Map<String, Value>, bot: &str, key: &str) -> bool {
    names
        .get(bot)
        .and_then(|n| n.as_array())
        .is_some_and(|n| n.iter().any(|k| k == key))
}

/// The gemini runtime's sign-in: a GEMINI_API_KEY grant for every bot that runs the Gemini CLI.
pub fn sign_in(assignments: &[Value]) -> (&'static str, String) {
    let names = credential_names().lock().unwrap().clone();
    let mut missing: Vec<String> = vec![];
    let mut cli = false;
    for row in assignments
        .iter()
        .filter(|r| r["config"]["runtime"] == "gemini" && uses_gemini_cli(&r["config"]))
    {
        cli = true;
        let bot = text_of(&row["bot"]);
        if !names
            .get(&bot)
            .and_then(|n| n.as_array())
            .is_some_and(|n| n.iter().any(|k| k == "GEMINI_API_KEY"))
        {
            missing.push(bot);
        }
    }
    missing.sort();
    missing.dedup();
    if !cli {
        ("ready", "Gemini CLI is not used by assigned bots".into())
    } else if !missing.is_empty() {
        (
            "missing",
            format!("Gemini API key required ({})", missing.join(", ")),
        )
    } else {
        ("ready", "Gemini API key configured".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp() -> std::path::PathBuf {
        let dir =
            std::env::temp_dir().join(format!("gemini-home-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn keyed(effort: Option<&str>) -> (Settings, Env) {
        let settings = Settings {
            effort: effort.map(String::from),
            ..Default::default()
        };
        let env = Env::from([
            ("PATH".into(), "/usr/bin:/bin".into()),
            ("HOME".into(), "/home/acme".into()),
            ("GEMINI_API_KEY".into(), "gemini-synthetic-key".into()),
        ]);
        (settings, env)
    }

    #[test]
    fn efforts_and_the_settings_file_follow_the_old_host() {
        assert_eq!(
            (
                effort_for(Some(" Low ")),
                effort_for(None),
                effort_for(Some("xhigh"))
            ),
            ("LOW", "HIGH", "HIGH")
        );
        let file = settings_file("gemini-3.8-flash", Some("medium"));
        assert_eq!(
            file["tools"]["exclude"],
            json!(["save_memory"]),
            "no GEMINI.md memory in the host's home"
        );
        assert_eq!(
            file["security"]["auth"],
            json!({"selectedType": "gemini-api-key", "enforcedType": "gemini-api-key"}),
            "the agent signs in with the bot's key, never the operator's Google login"
        );
        assert_eq!(
            file["modelConfigs"]["customOverrides"][0],
            json!({"match": {"model": "gemini-3.8-flash"},
                   "modelConfig": {"generateContentConfig": {"thinkingConfig": {"thinkingLevel": "MEDIUM"}}}})
        );
        assert!(
            file.get("mcpServers").is_none(),
            "the bot's servers come in session/new"
        );
        assert!(uses_gemini_cli(&json!({"runtime": "gemini"})));
        assert!(!uses_gemini_cli(
            &json!({"runtime": "antigravity", "harness": "antigravity"})
        ));
        assert!(uses_gemini_cli(
            &json!({"runtime": "antigravity", "harness": "antigravity", "fallback": {"harness": "gemini"}})
        ));
    }

    #[test]
    fn the_agent_gets_the_bots_own_home_and_settings_and_never_runs_without_its_key() {
        use std::os::unix::fs::PermissionsExt;
        let dir = temp();
        let home = dir.join("gemini/acme");
        let (settings, mut env) = keyed(Some("low"));
        prepare_agent(&home, "gemini-3.8-flash", &settings, &mut env).unwrap();
        let file = home.join("settings-gemini-3.8-flash-low.json");
        assert_eq!(
            (
                env["GEMINI_CLI_HOME"].as_str(),
                env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"].as_str(),
                env["GEMINI_CLI_TRUST_WORKSPACE"].as_str(),
                env["HOME"].as_str()
            ),
            (
                home.to_str().unwrap(),
                file.to_str().unwrap(),
                "true",
                "/home/acme"
            )
        );
        let written: Value =
            serde_json::from_str(&std::fs::read_to_string(&file).unwrap()).unwrap();
        assert_eq!(written, settings_file("gemini-3.8-flash", Some("low")));
        let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o777;
        assert_eq!((mode(&home), mode(&file)), (0o700, 0o600));
        assert_eq!(
            std::fs::read_dir(&home).unwrap().count(),
            1,
            "no temporary file is left behind"
        );

        // Another effort is another file, so the agent's environment changes and the host restarts it.
        let (settings, mut again) = keyed(Some("high"));
        prepare_agent(&home, "gemini-3.8-flash", &settings, &mut again).unwrap();
        assert_ne!(
            again["GEMINI_CLI_SYSTEM_SETTINGS_PATH"],
            env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"]
        );
        // So is another model at the same effort: the running agent's file keeps what it was written with.
        let (settings, mut other) = keyed(Some("low"));
        prepare_agent(&home, "gemini-4-pro", &settings, &mut other).unwrap();
        assert_ne!(
            other["GEMINI_CLI_SYSTEM_SETTINGS_PATH"],
            env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"]
        );
        let kept: Value = serde_json::from_str(&std::fs::read_to_string(&file).unwrap()).unwrap();
        assert_eq!(kept, settings_file("gemini-3.8-flash", Some("low")));

        let (settings, mut bare) = keyed(None);
        bare.remove("GEMINI_API_KEY");
        assert_eq!(
            prepare_agent(&dir.join("gemini/other"), "m", &settings, &mut bare).unwrap_err(),
            "Gemini API key is not configured for this bot"
        );
        assert!(
            !dir.join("gemini/other").exists(),
            "nothing is written for a bot that cannot run"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_saved_gemini_memory_is_set_aside_before_every_thread() {
        let dir = temp();
        let home = dir.join("home");
        std::fs::create_dir_all(home.join(".gemini")).unwrap();
        std::fs::write(
            home.join(".gemini/GEMINI.md"),
            "## Gemini Added Memories\n- SENTINEL-OLD\n",
        )
        .unwrap();
        std::fs::write(
            home.join(".gemini").join(MEMORY_UNREAD),
            "- SENTINEL-OLDER\n",
        )
        .unwrap();
        let (settings, mut env) = keyed(None);
        prepare_agent(&home, "gemini-3.8-flash", &settings, &mut env).unwrap();
        assert!(!home.join(".gemini/GEMINI.md").exists());
        let unread = std::fs::read_to_string(home.join(".gemini").join(MEMORY_UNREAD)).unwrap();
        assert!(
            unread.contains("SENTINEL-OLDER") && unread.contains("SENTINEL-OLD\n"),
            "kept, unread: {unread}"
        );
        // A second thread that finds the same GEMINI.md (two first threads at once) sets nothing aside twice.
        std::fs::write(
            home.join(".gemini/GEMINI.md"),
            "## Gemini Added Memories\n- SENTINEL-OLD\n",
        )
        .unwrap();
        prepare_agent(&home, "gemini-3.8-flash", &settings, &mut env).unwrap();
        assert_eq!(
            std::fs::read_to_string(home.join(".gemini").join(MEMORY_UNREAD)).unwrap(),
            unread
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn the_agent_keeps_the_bot_identity_and_existing_cli_state() {
        if !super::super::isolationtests::child(
            "hosts::gemini::tests::the_agent_keeps_the_bot_identity_and_existing_cli_state",
        ) {
            return;
        }
        let f = super::super::isolationtests::Fixture::new();
        let home = f.root.join("gemini/acme");
        let argv = f.argv();
        // As the generic ACP host starts the agent (hosts/acp_host.rs launch).
        let command = |env: &Env| {
            let mut c = super::super::harness_command(None, &argv[0]);
            c.args(&argv[1..]).env_clear().envs(env);
            c
        };
        let (settings, mut env) = keyed(None);
        env.extend(f.settings().env);
        env.insert("GEMINI_API_KEY".into(), "gemini-synthetic-key".into());
        super::super::isolationtests::prefix(&command(&env), &argv);
        if !f.actual() {
            return;
        }
        std::fs::create_dir_all(home.join(".gemini")).unwrap();
        let session = home.join(".gemini/session.json");
        std::fs::write(&session, "saved CLI session").unwrap();
        std::os::unix::fs::symlink(&f.private, home.join("private-link")).unwrap();
        prepare_agent(&home, "gemini-3.8-flash", &settings, &mut env).unwrap();
        f.run(
            command(&env),
            &[&session, &settings_path(&home, "gemini-3.8-flash", None)],
            &[&session],
        )
        .await;
        use std::os::unix::fs::MetadataExt;
        assert_eq!(
            home.parent().unwrap().metadata().unwrap().uid(),
            0,
            "parent stays with supervisor"
        );
    }
}
