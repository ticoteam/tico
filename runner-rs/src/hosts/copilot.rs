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
    std::fs::create_dir_all(home)
        .map_err(|e| format!("could not make the bot's Copilot home: {e}"))?;
    env.insert("COPILOT_HOME".into(), home.display().to_string());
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
}
