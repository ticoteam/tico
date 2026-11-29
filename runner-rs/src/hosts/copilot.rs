//! GitHub Copilot's glue on the generic ACP host (hosts/acp_host.rs runs it from runner-rs/harnesses/copilot.toml).
//! Each bot gets a Copilot home of its own (`COPILOT_HOME`), so its sessions, history, settings and MCP config are
//! never another bot's or the operator's `~/.copilot`, and it signs in only with its own COPILOT_GITHUB_TOKEN grant:
//! Copilot reads that ahead of the GH_TOKEN and GITHUB_TOKEN a turn's GitHub grant sets for `gh` (hosts::gitcred),
//! and ahead of any stored login. hosts/mod.rs reaches it through `prepare_agent` and `bot_key_sign_in`.

use crate::env::Env;
use crate::hosts::gemini::has_grant;
use crate::util::text_of;
use serde_json::Value;
use std::path::Path;

pub const KEY: &str = "COPILOT_GITHUB_TOKEN";

/// Before the agent starts, and before each thread opens on it: refuse a bot with no Copilot token of its own, make
/// its Copilot home, and point `env` at it.
pub fn prepare_agent(home: &Path, env: &mut Env) -> Result<(), String> {
    if env.get(KEY).is_none_or(|k| k.trim().is_empty()) {
        return Err(format!(
            "GitHub Copilot needs this bot's own {KEY} credential"
        ));
    }
    make_home(home).map_err(|e| format!("could not make the bot's Copilot home: {e}"))?;
    env.insert("COPILOT_HOME".into(), home.display().to_string());
    Ok(())
}

/// The home is private to the bot, and under runner isolation it is the bot user's, as Gemini's is: Copilot writes
/// its sessions and history there. The mode is set first, while the folder is still the supervisor's (it has no
/// CAP_FOWNER for one the bot user owns, from a turn before).
fn make_home(home: &Path) -> std::io::Result<()> {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};
    std::fs::create_dir_all(home)?;
    if std::fs::symlink_metadata(home)?.mode() & 0o777 != 0o700 {
        std::fs::set_permissions(home, std::fs::Permissions::from_mode(0o700))?;
    }
    crate::isolation::adopt_store(&[home.to_path_buf()]);
    Ok(())
}

/// The copilot runtime's sign-in: a COPILOT_GITHUB_TOKEN grant for every bot that runs it.
pub fn sign_in(assignments: &[Value]) -> (&'static str, String) {
    let mut missing: Vec<String> = assignments
        .iter()
        .filter(|r| r["config"]["runtime"] == "copilot")
        .map(|r| text_of(&r["bot"]))
        .filter(|bot| !has_grant(bot, KEY))
        .collect();
    missing.sort();
    missing.dedup();
    if missing.is_empty() {
        ("ready", "GitHub Copilot token configured".into())
    } else {
        (
            "missing",
            format!("GitHub Copilot token required ({})", missing.join(", ")),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp() -> std::path::PathBuf {
        let dir =
            std::env::temp_dir().join(format!("copilot-home-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn each_bot_runs_copilot_in_its_own_home_with_its_own_token_never_the_operators() {
        let dir = temp();
        // The operator's own Copilot, with an MCP server of theirs, in the runner's HOME.
        std::fs::create_dir_all(dir.join(".copilot")).unwrap();
        std::fs::write(
            dir.join(".copilot/mcp-config.json"),
            r#"{"mcpServers": {"owners": {"command": "owners-server"}}}"#,
        )
        .unwrap();
        let turn = |token: &str| {
            Env::from([
                ("HOME".to_string(), dir.display().to_string()),
                ("GH_TOKEN".to_string(), "runner-github-grant".to_string()),
                (KEY.to_string(), token.to_string()),
            ])
        };
        let (mut ana, mut ben) = (turn("ana-copilot"), turn("ben-copilot"));
        prepare_agent(&dir.join("copilot/ana"), &mut ana).unwrap();
        prepare_agent(&dir.join("copilot/ben"), &mut ben).unwrap();
        let home = |env: &Env| env["COPILOT_HOME"].clone();
        assert_eq!(home(&ana), dir.join("copilot/ana").display().to_string());
        assert_eq!(home(&ben), dir.join("copilot/ben").display().to_string());
        assert_ne!(
            home(&ana),
            home(&ben),
            "two bots never share sessions or history"
        );
        assert!(
            !home(&ana).starts_with(&dir.join(".copilot").display().to_string()),
            "never the operator's ~/.copilot, where their MCP servers are"
        );
        assert!(Path::new(&home(&ana)).is_dir());
        assert_eq!(
            ana[KEY], "ana-copilot",
            "the bot's own token, ahead of GH_TOKEN"
        );

        // No token of its own: refused, never run on the runner's GitHub grant or a stored login.
        for token in ["", "  "] {
            let mut bare = turn(token);
            let refused = prepare_agent(&dir.join("copilot/cy"), &mut bare).unwrap_err();
            assert!(refused.contains("COPILOT_GITHUB_TOKEN"), "{refused}");
            assert!(!bare.contains_key("COPILOT_HOME"));
        }
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn under_isolation_the_bot_user_owns_and_writes_its_copilot_home() {
        if !super::super::isolationtests::child(
            "hosts::copilot::tests::under_isolation_the_bot_user_owns_and_writes_its_copilot_home",
        ) {
            return;
        }
        let f = super::super::isolationtests::Fixture::new();
        let home = f.root.join("copilot/acme");
        let argv = f.argv();
        // As the generic ACP host starts the agent (hosts/acp_host.rs launch).
        let command = |env: &Env| {
            let mut c = super::super::harness_command(None, &argv[0]);
            c.args(&argv[1..]).env_clear().envs(env);
            c
        };
        let mut env = f.settings().env;
        env.insert(KEY.into(), "copilot-synthetic-fixture-token".into());
        super::super::isolationtests::prefix(&command(&env), &argv);
        if !f.actual() {
            return;
        }
        prepare_agent(&home, &mut env).unwrap();
        let session = home.join("session-state.json");
        f.run(command(&env), &[], &[&session]).await;
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let meta = home.metadata().unwrap();
        assert_eq!(meta.uid(), 10003, "the bot user's home");
        assert_eq!(meta.permissions().mode() & 0o777, 0o700);
        assert_eq!(
            home.parent().unwrap().metadata().unwrap().uid(),
            0,
            "parent stays with supervisor"
        );
        // A second turn finds the bot user's home and leaves it so.
        prepare_agent(&home, &mut env).unwrap();
        f.run(command(&env), &[&session], &[&session]).await;
    }
}
