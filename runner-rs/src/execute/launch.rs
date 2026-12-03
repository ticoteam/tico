//! The harness a turn runs: its host for the runtime, the MCP servers it can reach, the profile and key it signs in
//! with, and how that sign-in is billed.

use std::path::Path;

use serde_json::Value;

use crate::env::Env;
use crate::hosts::antigravity::AntigravityHost;
use crate::hosts::claude::ClaudeHost;
use crate::hosts::codex::CodexHost;
use crate::hosts::{self, Host};
use crate::profiles::Profile;
use crate::runner::Runner;
use crate::util::text_of;

use super::{billing_for, Fail};

#[cfg(test)]
use super::tests;

impl Runner {
    /// The bot's own bot.yaml MCP servers and its granted MCP tools' (`vault.mcp`) this harness can reach
    /// (crate::perbot::mcp_for_run); each problem is a diagnostic on the turn.
    pub(super) fn mcp_servers(
        &self,
        aid: &str,
        path: &Path,
        env: &Env,
        vault: &crate::env::Vault,
        runtime: &str,
    ) -> Vec<Value> {
        let (servers, problems) =
            crate::perbot::mcp_for_run(path, env, &vault.names, runtime, &vault.tools, &vault.mcp);
        for line in problems {
            self.diagnose(aid, &line);
        }
        servers
    }

    /// The host for `runtime` on this turn: Claude Code runs the installed (or tools-dir) `claude`, Codex its app
    /// server on the profile's CODEX_HOME.
    pub(super) fn make_host(
        &self,
        bot: &str,
        runtime: &str,
        env: &Env,
        profile: Option<&Profile>,
        tx: hosts::Events,
    ) -> Result<Host, Fail> {
        #[cfg(test)]
        if let Some(command) = tests::HOST_COMMANDS
            .with(|commands| commands.borrow().get(runtime).cloned())
            .or_else(|| tests::HOST_COMMAND.with(|command| command.borrow().clone()))
        {
            if runtime == "claude" || tests::HOST_CLAUDE.with(|claude| claude.get()) {
                // A fake Claude takes the next turn's prompt as a steer, so tests keep it only when they ask to.
                let keeper = tests::KEEP_CLAUDE
                    .with(|keep| keep.get())
                    .then(|| self.keeper.clone());
                return Ok(Host::Claude(ClaudeHost::with_keeper(
                    bot, command, tx, keeper,
                )));
            }
            if runtime == "antigravity" {
                let home = self.state.directory.join("agy").join(bot);
                return Ok(Host::Antigravity(AntigravityHost::new(
                    &home,
                    command,
                    tx,
                    self.keeper.clone(),
                )));
            }
            return Ok(Host::Pi(crate::hosts::pi::PiHost::new(
                bot,
                command,
                tx,
                self.pi.clone(),
            )));
        }
        #[cfg(test)]
        if let Some(mut own) = tests::HOST_CODEX.with(|env| env.borrow().clone()) {
            // The plan home the turn signs in from, as a real host gets it.
            if let Some(home) = env.get("CODEX_HOME") {
                own.insert("CODEX_HOME".into(), home.clone());
            }
            return Ok(Host::Codex(CodexHost::on_home(own, tx, None)));
        }
        // A CLI whose manifest says `protocol = "acp"` needs no host of its own. Its state folder is the bot's, where
        // the CLI's glue keeps one (the Gemini CLI's home, `gemini/<bot>` as before it moved onto this host).
        if let Some(spec) = crate::harness_tools::acp_spec(runtime) {
            return Ok(Host::Acp(crate::hosts::acp_host::AcpHost::on_home(
                bot,
                runtime,
                &crate::harness_tools::executable_for(runtime),
                spec,
                tx,
                Some(self.state.directory.join(runtime).join(bot)),
            )));
        }
        Ok(match runtime {
            "claude" => Host::Claude(ClaudeHost::with_keeper(
                bot,
                vec![crate::harness_tools::executable_for("claude")],
                tx,
                Some(self.keeper.clone()),
            )),
            "codex" => Host::Codex(CodexHost::on_home(
                env.clone(),
                tx,
                profile
                    .and_then(|p| p.home("codex"))
                    .map(|h| h.display().to_string())
                    .as_deref(),
            )),
            // Its conversation records, and the `agy` kept between the bot's turns (crate::keeper).
            "antigravity" => Host::Antigravity(AntigravityHost::new(
                &self.state.directory.join("agy").join(bot),
                vec![crate::harness_tools::executable_for("antigravity")],
                tx,
                self.keeper.clone(),
            )),
            "musecode" => Host::MuseCode(crate::hosts::musecode::MuseCodeHost::on_config(
                bot,
                vec![crate::harness_tools::executable_for("musecode")],
                None,
                crate::isolation::bot_state(&self.state.directory).join("musecode"),
                (
                    crate::hosts::musecode::config_home(profile),
                    crate::hosts::musecode::data_home(profile),
                ),
                tx,
            )),
            "pi" => Host::Pi(crate::hosts::pi::PiHost::new(
                bot,
                vec![crate::harness_tools::executable_for("pi")],
                tx,
                self.pi.clone(),
            )),
            "" => return Err(Fail::runtime(crate::readiness::NO_RUNTIME)),
            other => return Err(Fail::runtime(format!("Unsupported local runtime: {other}"))),
        })
    }

    /// `subscription` when the runtime is signed in with a plan on this profile, else `api` (service.py billing).
    pub(super) fn billing(&self, runtime: &str, profile: Option<&Profile>) -> &'static str {
        let rows = self.runtime_rows.lock().unwrap();
        let mut row = rows.get(runtime).cloned().unwrap_or(Value::Null);
        if let Some(p) = profile {
            if row["profiles"][&p.name].is_object() {
                row = row["profiles"][&p.name].clone();
            }
        }
        billing_for(runtime, &text_of(&row["detail"]))
    }

    /// The key on this computer a turn of `runtime` signs in with, set unless a grant set one: always for a CLI that
    /// reads its key from the turn's environment only (`api_key_in_turn`), and for one that reads it there or from a
    /// login of its own (Claude Code) when the key is this computer's own from the app (a person added it in place of
    /// any login) or readiness found no login and reported the key. Never for a subscription with its own home.
    pub(super) fn turn_key(
        &self,
        runtime: &str,
        profile: Option<&Profile>,
    ) -> Option<(String, String)> {
        let caps = crate::harness_tools::caps(runtime);
        if profile.is_some_and(|p| !p.share_operator) {
            return None;
        }
        let (name, key) = self.sign_in.headless_secret(runtime)?;
        let own = self
            .sign_in
            .key_source(runtime)
            .is_some_and(|(_, source)| source == "computer");
        let reported = || {
            text_of(
                &self
                    .runtime_rows
                    .lock()
                    .unwrap()
                    .get(runtime)
                    .cloned()
                    .unwrap_or_default()["detail"],
            ) == format!("Signed in with {name}")
        };
        let by_key = caps.api_key_in_turn
            || caps.api_keys == "computer" && caps.api_key_login.is_empty() && (own || reported());
        by_key.then_some((name, key))
    }

    pub(super) fn turn_profile(&self, attempt: &Value) -> Result<Option<Profile>, Fail> {
        let rows = self.runtime_rows.lock().unwrap().clone();
        let assignments = self.assignments_seen();
        let bot = text_of(&attempt["bot"]);
        let rejected =
            |runtime: &str, p: &Profile| self.sign_in.rejection(runtime, Some(p), &bot).is_some();
        crate::profiles::turn_profile(
            &self.config_now().data,
            attempt,
            &rows,
            &assignments,
            &rejected,
        )
        .map_err(Fail::unavailable)
    }
}
