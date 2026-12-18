//! The models a Codex login can run, listed the way T3 Code lists them (pingdotgg/t3code at b3b67b31860d,
//! apps/server/src/provider/CodexProvider.ts `requestAllCodexModels` and `requestCodexChatGptModels`, MIT): every page
//! of the app-server's `model/list`, which leaves out hidden models, each with the reasoning efforts it takes. A
//! ChatGPT login's app-server refreshes its catalog online as it starts, so the list is read again once
//! models_cache.json is newer than the process, or after a short wait with what it listed first.

use std::path::Path;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::BufReader;

/// The client name every Tico app-server sends in `initialize`.
pub const CLIENT_NAME: &str = "tico-keeper";
/// Codex tailors its model catalog to the client's originator. Set at spawn, so the refresh the app-server makes before
/// `initialize` asks as Tico too, and never writes the plain CLI's catalog into a shared CODEX_HOME (T3 Code's
/// `codexAppServerEnvironment`).
pub const ORIGINATOR_ENV: &str = "CODEX_INTERNAL_ORIGINATOR_OVERRIDE";
/// A broken cursor never pages forever.
const MAX_PAGES: usize = 20;
/// The most models a usage report carries (backend/claude_login.py UsageResult.codex_models).
pub const MAX_MODELS: usize = 100;
/// T3 Code's CODEX_CATALOG_REFRESH_TIMEOUT_MS and CODEX_CATALOG_REFRESH_POLL.
const REFRESH_WAIT: Duration = Duration::from_secs(3);
const REFRESH_POLL: Duration = Duration::from_millis(100);

/// One `model/list` page as `{slug, efforts, default_effort, display_name}` rows, hidden models left out. A server sent
/// the list without asking `display_names` has no `display_name` field (`without_names`).
pub fn parse(page: &Value) -> Vec<Value> {
    page["data"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|m| m["hidden"] != true)
        .filter_map(|m| {
            let slug = m["model"].as_str().or(m["id"].as_str())?.trim();
            if slug.is_empty() || slug.len() > 80 {
                return None;
            }
            let efforts: Vec<&str> = m["supportedReasoningEfforts"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|e| e["reasoningEffort"].as_str())
                .filter(|e| !e.is_empty() && e.len() <= 20)
                .take(12)
                .collect();
            let default = m["defaultReasoningEffort"]
                .as_str()
                .filter(|e| !e.is_empty() && e.len() <= 20);
            let name = m["displayName"]
                .as_str()
                .map(str::trim)
                .filter(|n| !n.is_empty() && n.chars().count() <= 80);
            Some(json!({"slug": slug, "efforts": efforts, "default_effort": default, "display_name": name}))
        })
        .collect()
}

/// `models` without their `display_name`, for a server whose usage job does not ask for names: it refuses fields it
/// does not know.
pub fn without_names(models: &mut [Value]) {
    for m in models {
        if let Some(row) = m.as_object_mut() {
            row.remove("display_name");
        }
    }
}

/// When `home`'s models_cache.json was last fetched, in epoch milliseconds.
pub fn fetched_at_ms(home: &Path) -> Option<i64> {
    let text = std::fs::read_to_string(home.join("models_cache.json")).ok()?;
    let value: Value = serde_json::from_str(&text).ok()?;
    let at = crate::util::parse_iso(value["fetched_at"].as_str()?);
    (at > 0.0).then(|| (at * 1000.0).round() as i64)
}

type Lines = tokio::io::Lines<BufReader<tokio::process::ChildStdout>>;

/// Every page of `model/list`, each request numbered from `id` on; Err when a page fails or the pages never end.
pub async fn list_all(
    stdin: &mut tokio::process::ChildStdin,
    lines: &mut Lines,
    id: &mut u64,
) -> Result<Vec<Value>, ()> {
    let mut out: Vec<Value> = vec![];
    let mut cursor: Option<String> = None;
    for _ in 0..MAX_PAGES {
        *id += 1;
        let params = cursor
            .as_ref()
            .map_or_else(|| json!({}), |c| json!({"cursor": c}));
        let page =
            crate::subscription_refresh::rpc(stdin, lines, *id, "model/list", params).await?;
        for row in parse(&page) {
            if !out.iter().any(|seen| seen["slug"] == row["slug"]) {
                out.push(row);
            }
        }
        cursor = page["nextCursor"]
            .as_str()
            .filter(|c| !c.is_empty())
            .map(String::from);
        if cursor.is_none() {
            return Ok(out);
        }
    }
    // Still a next page after MAX_PAGES: a cut list would hide every model past it, so none is sent.
    Err(())
}

/// A ChatGPT login's models: listed, then listed again once the app-server's online refresh has written `home`'s
/// cache (newer than `spawned_ms`), or the first list when no refresh lands within REFRESH_WAIT. Err when the list
/// after the refresh fails: the one before it may name models the plan no longer runs.
pub async fn list_chatgpt(
    stdin: &mut tokio::process::ChildStdin,
    lines: &mut Lines,
    id: &mut u64,
    home: &Path,
    spawned_ms: i64,
) -> Result<Vec<Value>, ()> {
    let first = list_all(stdin, lines, id).await?;
    let until = Instant::now() + REFRESH_WAIT;
    while !fetched_at_ms(home).is_some_and(|at| at >= spawned_ms) {
        if Instant::now() >= until {
            crate::util::log(
                "codex: the model catalog was not refreshed in time; using the cached one",
            );
            return Ok(first);
        }
        tokio::time::sleep(REFRESH_POLL).await;
    }
    list_all(stdin, lines, id).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_page_keeps_listed_models_with_their_efforts_and_drops_hidden_ones() {
        let page = json!({"data": [
            {"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol", "hidden": false, "defaultReasoningEffort": "low",
             "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": ""},
                                           {"reasoningEffort": "ultra", "description": ""}]},
            {"id": "codex-auto-review", "model": "codex-auto-review", "hidden": true, "defaultReasoningEffort": "medium",
             "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
            {"id": "gpt-7-preview", "model": "gpt-7-preview", "hidden": false,
             "supportedReasoningEfforts": [{"reasoningEffort": "persistent"}]},
            {"id": "", "model": "", "hidden": false}
        ], "nextCursor": null});
        let mut rows = parse(&page);
        assert_eq!(
            rows,
            vec![
                json!({"slug": "gpt-6.2-sol", "efforts": ["low", "ultra"], "default_effort": "low", "display_name": "GPT-6.2-Sol"}),
                json!({"slug": "gpt-7-preview", "efforts": ["persistent"], "default_effort": null, "display_name": null}),
            ]
        );
        without_names(&mut rows);
        assert_eq!(
            rows[0],
            json!({"slug": "gpt-6.2-sol", "efforts": ["low", "ultra"], "default_effort": "low"})
        );
    }

    #[test]
    fn the_cache_stamp_is_read_in_milliseconds() {
        let dir = std::env::temp_dir().join(format!("codex-models-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        assert_eq!(fetched_at_ms(&dir), None);
        std::fs::write(
            dir.join("models_cache.json"),
            r#"{"fetched_at": "2026-11-28T10:00:00.250Z", "models": []}"#,
        )
        .unwrap();
        assert_eq!(fetched_at_ms(&dir), Some(1_795_860_000_250));
        let _ = std::fs::remove_dir_all(&dir);
    }
}
