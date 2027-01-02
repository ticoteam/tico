//! The Pi coding-agent host: `pi --mode rpc`, for the models with no CLI of their own, through OpenRouter. One
//! process serves a thread's turns and stays up between them (`Pool`); the session id is the thread id and the
//! sessions live in the workspace:
//!
//!     pi --mode rpc --provider openrouter --model deepseek/deepseek-v4.1-flash --thinking low
//!        --tools read,bash,edit,write,grep,find,ls --session-id <uuid> --session-dir <dir> --approve
//!
//! A turn is a `prompt` command and ends at pi's `agent_settled`; a message for a running turn is a `steer`, which pi
//! writes in after the turn's tool calls and before its next model call; `compact_first` is a `compact`. A turn that
//! would start pi differently (its model, environment, granted secrets or agent directory) starts it again on the same
//! session file; a new effort is a `set_thinking_level`, as `--thinking` would set it.
//!
//! The turn's MCP servers (the hub, the bot's streamable HTTP servers and the repository's `.mcp.json`) are its agent
//! directory's `mcp.json` (`mcp_json`), with `--tools` naming no `mcp__` entry so they stay callable. There are no
//! permission prompts (the bot also reaches Tico with the tico CLI over bash). OPENROUTER_API_KEY reaches the process
//! from the bot's granted credential.
//!
//! The Tico AI Gateway's models (a level and Fast, such as `tico-medium-1.0` or `tico-high-fast-1.0`) run on pi too,
//! as pi's custom provider `tico` over the Gateway's OpenAI-chat endpoint: the server hands a run on one the gateway key and URL
//! (TICOAI_GATEWAY_KEY / TICOAI_GATEWAY_URL, backend/gateway_connection.py), and the turn's pi reads a `models.json`
//! naming that URL and the key's variable, never the key itself.

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;
use tokio::sync::{mpsc, oneshot, watch};

use super::{event, failed, hub_mcp_server_by_name, int_of, is_limit, Events, HostError, Settings};
use crate::env::Env;
use crate::redact::Redactor;
use crate::turn_sweep::{self, MARK_ENV};
use crate::util::{log, text_of, truthy};

pub const PROVIDER: &str = "openrouter";
/// Catalog id -> OpenRouter model id (clients/openrouter.py MODELS, shared with the server's decision model).
pub const MODELS: &[(&str, &str)] = &[
    ("deepseek-v4.1-flash", "deepseek/deepseek-v4.1-flash"),
    ("deepseek-v4-pro", "deepseek/deepseek-v4-pro"),
    ("kimi-k3", "moonshotai/kimi-k3"),
    ("kimi-k2.7-code", "moonshotai/kimi-k2.7-code"),
    ("llama-4-maverick", "meta-llama/llama-4-maverick"),
    ("mistral-medium-3.5", "mistralai/mistral-medium-3-5"),
    ("devstral-2512", "mistralai/devstral-2512"),
    ("minimax-m3.1-flash", "minimax/minimax-m3.1-flash"),
];
const DEFAULT_MODEL: &str = "deepseek-v4.1-flash";
/// The Tico AI Gateway's chat models: pi's custom provider `tico` (`gateway_models_json`).
pub const GATEWAY_PROVIDER: &str = "tico";
/// Lineup 3's first versions (backend/gateway_tiers.py); another version or tier is added per turn
/// (`gateway_models_json_for`).
pub const GATEWAY_MODELS: &[(&str, &str)] = &[
    ("tico-xlow-1.0", "Tico X-Low 1.0"),
    ("tico-xlow-fast-1.0", "Tico X-Low Fast 1.0"),
    ("tico-low-1.0", "Tico Low 1.0"),
    ("tico-low-fast-1.0", "Tico Low Fast 1.0"),
    ("tico-medium-1.0", "Tico Medium 1.0"),
    ("tico-medium-fast-1.0", "Tico Medium Fast 1.0"),
    ("tico-high-1.0", "Tico High 1.0"),
    ("tico-high-fast-1.0", "Tico High Fast 1.0"),
    ("tico-xhigh-1.0", "Tico X-High 1.0"),
    ("tico-xhigh-fast-1.0", "Tico X-High Fast 1.0"),
];
pub const GATEWAY_KEY_ENV: &str = "TICOAI_GATEWAY_KEY";
pub const GATEWAY_URL_ENV: &str = "TICOAI_GATEWAY_URL";
/// The turn's own directory for pi's Gateway configuration, set with the relay (gateway_relay.rs `turn_dir`).
pub const GATEWAY_DIR_ENV: &str = "TICOAI_GATEWAY_DIR";
const GATEWAY_DEFAULT_URL: &str = "https://updates.tico.team/v1/gateway";
/// The fallback context window when the Gateway catalog omits it (`gateway_models_json_for`).
const GATEWAY_CONTEXT_WINDOW: i64 = 200_000;
/// pi's own `compaction.reserveTokens`, the least room it keeps, and the least a compaction point is given: the least
/// Compact at Tico offers (backend/providers.py COMPACT_SIZES), which is also Claude Code's own floor.
const PI_RESERVE_DEFAULT: i64 = 16_384;
const PI_COMPACT_FLOOR: i64 = 100_000;
/// pi 1.5 declares an MCP tool only when `--tools` names it: every server is `deferred` (`mcp_json`), so `tool_search`
/// loads a server's tools when the model asks, and none is declared before (the hub's 457 would be about 95k tokens).
const TOOLS: &str = "read,bash,edit,write,grep,find,ls,tool_search";
/// The hub server's line in pi's system prompt; `tool_search` ranks the hub's tools by it.
const HUB_DESCRIPTION: &str =
    "Tico: tasks, messages, files, pages, goals, approvals and the rest of your team's work";

/// The catalog ids, sorted (readiness `models`).
pub fn model_names() -> Vec<String> {
    let mut names: Vec<String> = MODELS
        .iter()
        .chain(GATEWAY_MODELS)
        .map(|(k, _)| k.to_string())
        .collect();
    names.sort();
    names
}

/// The OpenRouter id for a catalog id; one that is already OpenRouter's (or unknown) passes through.
pub fn model_for(model: Option<&str>) -> String {
    let m = model.unwrap_or_default().trim();
    let m = if m.is_empty() || m == "default" {
        DEFAULT_MODEL
    } else {
        m
    };
    MODELS
        .iter()
        .find(|(k, _)| *k == m)
        .map_or(m, |(_, v)| v)
        .to_string()
}

/// Whether `model` is one of the Tico AI Gateway's, run as pi's `tico` provider.
pub fn is_gateway(model: Option<&str>) -> bool {
    model.is_some_and(|m| m.trim().starts_with("tico-"))
}

/// pi's `models.json` for the Gateway: its OpenAI-chat endpoint at `url` (the runner's relay, gateway_relay.rs), the
/// token read from GATEWAY_KEY_ENV when pi makes a request. It holds no secret. The models take text and tools only
/// here: `gateway_models_json_for` adds images for a model the catalog says reads them. They reason, so pi sends the bot's effort as `reasoning_effort`; pi drops it for a model not marked `reasoning`. The Gateway
/// takes none, minimal, low, medium, high and xhigh, so pi's `max` (`effort_for`) goes as `xhigh`.
#[cfg(test)]
pub fn gateway_models_json(url: &str) -> Value {
    gateway_models_json_for(url, None, &Value::Null, &Value::Null)
}

/// What pi is told a Gateway model reads: text, and images when the server's `gateway_inputs` (the catalog's `inputs`
/// for that model, backend/models_preset.py `with_gateway_inputs`) lists `image` for `id`. PDFs are not a pi input and
/// are left out. A model the server says nothing about (an older server) is text only.
fn gateway_input_for(inputs: &Value, id: &str) -> Vec<&'static str> {
    let image = inputs[id]
        .as_array()
        .is_some_and(|kinds| kinds.iter().any(|k| k.as_str() == Some("image")));
    if image {
        vec!["text", "image"]
    } else {
        vec!["text"]
    }
}

/// `gateway_models_json` that also names `model`, the one this turn asks for, when it is not among GATEWAY_MODELS: the
/// Gateway's tiers and versions are not a list the runner is built with (backend/gateway_tiers.py), and pi runs only
/// a model its `models.json` names. `inputs` is the turn's `gateway_inputs` ({model id: what it reads}), Null when the
/// server sent none.
pub fn gateway_models_json_for(
    url: &str,
    model: Option<&str>,
    inputs: &Value,
    limits: &Value,
) -> Value {
    let url = url.trim().trim_end_matches('/');
    let asked = model
        .map(str::trim)
        .filter(|m| m.starts_with("tico-") && !GATEWAY_MODELS.iter().any(|(id, _)| id == m));
    let models: Vec<Value> = GATEWAY_MODELS
        .iter()
        .map(|(id, name)| (*id, *name))
        .chain(asked.map(|m| (m, m)))
        .map(|(id, name)| json!({"id": id, "name": name, "input": gateway_input_for(inputs, id), "reasoning": true,
                                 "thinkingLevelMap": {"max": "xhigh"}, "contextWindow": gateway_limit(&limits[id], "contextWindow", GATEWAY_CONTEXT_WINDOW),
                                 "maxTokens": gateway_limit(&limits[id], "maxTokens", 32_000)}))
        .collect();
    json!({"providers": {GATEWAY_PROVIDER: {
        "baseUrl": if url.is_empty() { GATEWAY_DEFAULT_URL } else { url },
        "api": "openai-completions",
        "apiKey": format!("${GATEWAY_KEY_ENV}"),
        "models": models,
    }}})
}

fn gateway_limit(limits: &Value, key: &str, fallback: i64) -> i64 {
    limits[key].as_i64().filter(|n| *n > 0).unwrap_or(fallback)
}

/// The agent directory a pi turn reads its configuration from: the turn's own (GATEWAY_DIR_ENV, removed with its relay),
/// else `<workspace>/runtime/pi-agent/<bot>/<what it holds>` (`write_agent_dir`). Every turn's holds its `mcp.json`
/// (`mcp_json`); a Gateway turn's holds `models.json` and `settings.json` too (`gateway_models_json_for`, the turn's own
/// pi settings).
pub(crate) fn gateway_agent_dir(settings: &Settings, env: &Env) -> Option<PathBuf> {
    let models = gateway_models_json_for(
        env.get(GATEWAY_URL_ENV)
            .map(String::as_str)
            .unwrap_or_default(),
        settings.model.as_deref(),
        &settings.gateway_inputs,
        &settings.gateway_limits,
    );
    let settings_json = json!({"retry": {"enabled": false}, "shellCommandPrefix": format!("unset {GATEWAY_KEY_ENV}")});
    let settings_json = with_compaction(
        settings_json,
        Some(gateway_limit(
            &settings.gateway_limits[settings.model.as_deref().unwrap_or_default().trim()],
            "contextWindow",
            GATEWAY_CONTEXT_WINDOW,
        )),
        &settings.compact_at,
    );
    write_agent_dir(
        settings,
        env,
        json!({"models.json": models, "settings.json": settings_json}),
    )
}

/// The agent directory of a turn on another provider: its `mcp.json`, and a `settings.json` that says only what its
/// model's compaction needs (`{}` where the model's window is not known, so a stale one is cleared).
fn agent_dir(settings: &Settings, env: &Env) -> Option<PathBuf> {
    let window = openrouter_context_window(&model_for(settings.model.as_deref()));
    write_agent_dir(
        settings,
        env,
        json!({"settings.json": with_compaction(json!({}), window, &settings.compact_at)}),
    )
}

/// The name of a bot's shared agent directory for exactly `files`: 16 hex digits of their digest.
fn agent_dir_name(files: &Value) -> String {
    let text = files.to_string();
    ring::digest::digest(&ring::digest::SHA256, text.as_bytes()).as_ref()[..8]
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// The context window of an OpenRouter model, where Tico knows it. None for every model for now (nothing in the runner
/// or the catalog states one): such a turn keeps pi's own compaction.reserveTokens.
fn openrouter_context_window(_model: &str) -> Option<i64> {
    None
}

/// The room pi keeps below a model's `window` (its `compaction.reserveTokens`, pi compacting once a session passes
/// `window - reserveTokens`) so that it compacts at `compact_at`, the bot's Compact at. Kept between pi's default and a
/// compaction point of PI_COMPACT_FLOOR: a Compact at past the window is the window's own edge, not pi's default.
pub fn reserve_tokens(window: i64, compact_at: &Value) -> i64 {
    let ceil = (window - PI_COMPACT_FLOOR).max(PI_RESERVE_DEFAULT);
    (window - super::compact_at(compact_at)).clamp(PI_RESERVE_DEFAULT, ceil)
}

/// `settings` (pi's settings.json) with the compaction `compact_at` needs for a model of `window` tokens; pi's own when
/// the window is not known.
fn with_compaction(mut settings: Value, window: Option<i64>, compact_at: &Value) -> Value {
    if let Some(window) = window {
        settings["compaction"] = json!({"reserveTokens": reserve_tokens(window, compact_at)});
    }
    settings
}

/// Writes `files` (name -> JSON) and the turn's `mcp.json` into the turn's agent directory; the directory's path, or None.
/// Without a directory of the turn's own (GATEWAY_DIR_ENV), it is the bot's folder for exactly these files,
/// `<workspace>/runtime/pi-agent/<bot>/<digest of the files>`: two of the bot's turns starting together with different
/// servers (a person's chat with the hub's `tico`, a notice wake with HUB_MCP off) each read their own `mcp.json`, never
/// the other's, and turns with the same configuration share one folder, so a kept process's fingerprint holds. A bot has
/// one such folder per configuration it ran with: a few small files each, so none is removed.
fn write_agent_dir(settings: &Settings, env: &Env, mut files: Value) -> Option<PathBuf> {
    let root = env
        .get("HUB_WORKSPACE")
        .filter(|w| !w.is_empty())
        .cloned()
        .unwrap_or_else(|| {
            if settings.cwd.is_empty() {
                ".".into()
            } else {
                settings.cwd.clone()
            }
        });
    let bot = if settings.slug.is_empty() {
        "pi"
    } else {
        settings.slug.as_str()
    };
    files["mcp.json"] = mcp_json(settings, env);
    let dir = match env.get(GATEWAY_DIR_ENV).filter(|d| !d.is_empty()) {
        Some(own) => PathBuf::from(own),
        None => PathBuf::from(root)
            .join("runtime")
            .join("pi-agent")
            .join(bot)
            .join(agent_dir_name(&files)),
    };
    if settings
        .identity
        .or_else(crate::isolation::identity)
        .is_none()
    {
        // The turn runs as the runner's own user: nothing to step down to, so no Python to start.
        return write_own_agent_dir(&dir, &files).ok().map(|()| dir);
    }
    // The agent directory can be changed by the turn. Prepare it as that unprivileged user;
    // no privileged open or write may follow a link planted by a harness or a sibling. Isolated (-I): with no HOME,
    // Python finds the passwd home, the shared one, and would run a sibling's user site as the turn user.
    let mut child = crate::isolation::std_command_as(settings.identity, crate::env::python())
        .env_clear()
        .args([
            "-I",
            "-c",
            r#"import json,os,sys,secrets
root=sys.argv[1]
os.makedirs(root,mode=0o700,exist_ok=True)
body=json.load(sys.stdin)
for name,value in body.items():
 final=os.path.join(root,name)
 tmp=os.path.join(root,f".{name}.{os.getpid()}.{secrets.token_hex(8)}")
 fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
 with os.fdopen(fd,'w') as out: json.dump(value,out)
 os.replace(tmp,final)
"#,
            &dir.display().to_string(),
        ])
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .spawn()
        .ok()?;
    {
        use std::io::Write;
        let body = serde_json::to_vec(&files).ok()?;
        child.stdin.take()?.write_all(&body).ok()?;
    }
    if !child.wait().ok()?.success() {
        return None;
    }
    Some(dir)
}

/// `write_agent_dir`'s files when the turn runs as the runner's own user, written as its Python does under isolation:
/// the folder made 0700 when new, and each file created new beside its name (0600, never through a link) and moved
/// into place, so a reader sees the old file or the new one whole.
fn write_own_agent_dir(dir: &Path, files: &Value) -> std::io::Result<()> {
    use std::io::Write;
    use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
    if let Some(parent) = dir.parent() {
        std::fs::create_dir_all(parent)?;
    }
    match std::fs::DirBuilder::new().mode(0o700).create(dir) {
        Err(e) if e.kind() != std::io::ErrorKind::AlreadyExists => return Err(e),
        _ => {}
    }
    for (name, value) in files.as_object().into_iter().flatten() {
        let temp = dir.join(format!(
            ".{name}.{}.{}",
            std::process::id(),
            uuid::Uuid::new_v4().simple()
        ));
        let mut out = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&temp)?;
        let written = serde_json::to_writer(&mut out, value)
            .map_err(std::io::Error::other)
            .and_then(|()| out.flush())
            .and_then(|()| std::fs::rename(&temp, dir.join(name)));
        if written.is_err() {
            let _ = std::fs::remove_file(&temp);
        }
        written?;
    }
    Ok(())
}

/// pi's `mcp.json` for a turn: the same servers Claude Code is given (hosts/claude.rs `argv`), in pi's format. The
/// repository's own `.mcp.json` comes first, then the bot's declared servers, then the hub, each replacing the one before
/// by name. An SSE server (a repository's, not the bot's: those are filtered by the manifest) is left out, since pi
/// refuses it. Every server is `deferred`: its tools are found with `tool_search` (`TOOLS`), never declared up front.
/// Secrets stay `${VAR}`: the hub's variables are named there and pi reads them from the turn's environment.
pub fn mcp_json(settings: &Settings, env: &Env) -> Value {
    let project = if settings.cwd.is_empty() {
        None
    } else {
        std::fs::read_to_string(std::path::Path::new(&settings.cwd).join(".mcp.json")).ok()
    };
    let project = project
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
        .and_then(|v| v.get("mcpServers").and_then(Value::as_object).cloned())
        .unwrap_or_default();
    let mut servers: serde_json::Map<String, Value> = project
        .into_iter()
        .filter(|(_, s)| s.is_object() && s["type"] != "sse")
        .map(|(name, mut s)| {
            s["exposure"] = json!("deferred");
            (name, s)
        })
        .collect();
    servers.extend(crate::mcp::pi_config(&settings.mcp_servers));
    // `tico` is the hub's reserved name (crate::mcp::TICO_SERVER): a project's own `tico` never starts, even on a turn
    // that starts no hub server (`HUB_MCP` off), so the `HUB_TOKEN` exemption below only ever reaches the hub.
    servers.remove(crate::mcp::TICO_SERVER);
    if let Some(hub) = hub_mcp_server_by_name(env) {
        servers.insert("tico".into(), json!({"command": hub["command"], "args": hub["args"], "env": hub["env"], "exposure": "deferred", "description": HUB_DESCRIPTION}));
    }
    // pi starts a stdio server with the whole process environment, so the Gateway key (hidden from bash by
    // settings.json), the model keys and the hub token would reach it. An empty value in the server's own env
    // overrides what it inherits. A server's own env may still name a model key or the hub token (a declared server
    // can need one), but never the Gateway key; the hub server keeps its `${HUB_TOKEN}`.
    for (name, row) in servers.iter_mut() {
        if row.get("command").is_some() {
            let mut own = row["env"].as_object().cloned().unwrap_or_default();
            for key in MCP_BLANKED_ENV
                .iter()
                .copied()
                .filter(|k| *k != "HUB_TOKEN" || name.as_str() != "tico")
            {
                if !own.contains_key(key) {
                    own.insert(key.into(), json!(""));
                }
            }
            own.insert(GATEWAY_KEY_ENV.into(), json!(""));
            row["env"] = Value::Object(own);
        }
    }
    json!({"mcpServers": servers})
}

/// The variables a stdio MCP server is started without: the model provider keys a pi turn may hold, and the hub's token
/// (every server but the hub, which gets it through `${HUB_TOKEN}`). The Gateway key is blanked separately, always.
const MCP_BLANKED_ENV: &[&str] = &[
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "XAI_API_KEY",
    "GEMINI_API_KEY",
    "HUB_TOKEN",
];

/// Loopback hosts, added to NO_PROXY for a Gateway turn. pi sends every request through the environment's proxy
/// (a CONNECT tunnel, even for plain http), so a proxy without a loopback bypass would carry a plain-http local
/// Gateway's request, key and all, and reach its own loopback, not this computer's.
const LOOPBACK: &[&str] = &["localhost", "127.0.0.1", "::1"];

fn bypass_proxy_for_loopback(env: &mut Env) {
    for name in ["NO_PROXY", "no_proxy"] {
        let mut hosts: Vec<String> = env
            .get(name)
            .map(|v| {
                v.split(',')
                    .map(|h| h.trim().to_string())
                    .filter(|h| !h.is_empty())
                    .collect()
            })
            .unwrap_or_default();
        for host in LOOPBACK {
            if !hosts.iter().any(|h| h.eq_ignore_ascii_case(host)) {
                hosts.push(host.to_string());
            }
        }
        env.insert(name.into(), hosts.join(","));
    }
}

/// The Tico AI Gateway's error codes (the same on every endpoint), each with the fixed message it is sent with. pi
/// prints a refusal as `<status>: <the error object>`, code included, but an error inside a stream only by its message,
/// so either names it.
const GATEWAY_ERRORS: &[(&str, &str)] = &[
    ("cap_reached", "monthly cap is reached"),
    ("revoked_key", "gateway key was revoked"),
    ("unknown_key", "unknown gateway key"),
    ("rate_limited", "too many refused keys"),
    ("out_of_credit", "this company is out of credit"),
    ("unknown_model", "unknown model. tico models"),
    ("unsupported_field", "take text and tools only"),
    ("bad_request", "not a chat completion the gateway can send"),
    ("upstream_refused", "refused this request as it was sent"),
    ("no_route", "no route for this model"),
    ("upstream_unavailable", "the model is unavailable"),
];

/// The Gateway's code in a model error pi printed, if it is one of the Gateway's.
pub fn gateway_code(text: &str) -> Option<&'static str> {
    let lower = text.to_lowercase();
    let squeezed: String = lower.chars().filter(|c| !c.is_whitespace()).collect();
    GATEWAY_ERRORS
        .iter()
        .find(|(code, _)| squeezed.contains(&format!("\"code\":\"{code}\"")))
        .map(|(code, _)| *code)
        .or_else(|| {
            GATEWAY_ERRORS
                .iter()
                .find(|(code, said)| lower.contains(code) || lower.contains(said))
                .map(|(code, _)| *code)
        })
        .or_else(|| {
            lower
                .contains("gateway cap reached")
                .then_some("cap_reached")
        })
        // Its Cloudflare edge answering in its place (a 502 page): the Gateway is unavailable.
        .or_else(|| crate::hosts::is_edge_outage(text).then_some("upstream_unavailable"))
}

/// The Gateway's own message in a refusal pi printed as `<status>: {"code": .., "message": ..}`, if it has one.
fn gateway_said(text: &str) -> Option<String> {
    let body = &text[text.find('{')?..];
    let error: Value = serde_json::from_str(body).ok()?;
    let error = if error["error"].is_object() {
        &error["error"]
    } else {
        &error
    };
    error["message"]
        .as_str()
        .map(|m| m.trim().chars().take(200).collect())
        .filter(|m: &String| !m.is_empty())
}

// Pi delivers a failed HTTP response as a status and JSON error object on the assistant message.
fn gateway_failure_status(error: &str) -> Option<&'static str> {
    let (status, body) = error.split_once(':')?;
    let payload: Value = serde_json::from_str(body).ok()?;
    let code = payload["error"]["code"]
        .as_str()
        .or(payload["code"].as_str())?;
    match (status.trim(), code) {
        ("429", "cap_reached" | "rate_limited" | "out_of_credit") => Some("api_error_429"),
        ("401", "unknown_key" | "revoked_key") => Some("api_error_401"),
        _ => None,
    }
}

/// A model error of a turn on the Tico AI Gateway in words a person reads, ending with the Gateway's code; anything
/// that isn't the Gateway's as it came. The cap still reads as a spend limit, `rate_limited` as a rate limit,
/// `out_of_credit` by its code (a limit, so the turn goes to its fallback) and a refused key as an invalid API key, so
/// the runner's limit and sign-in rules (hosts/mod.rs) classify them; the server
/// (backend/execution.py) decides from the code what is retried, when.
pub fn plain_error(text: &str) -> String {
    let Some(code) = gateway_code(text) else {
        return text.to_string();
    };
    match code {
        "cap_reached" => "Agent Tools cap reached: this Agent Tools key has used its monthly spend limit (cap_reached)".into(),
        // One plain message for both: a person can't tell a revoked key from a mistyped one, and needn't.
        "revoked_key" | "unknown_key" => format!("Tico models: Agent Tools key not recognised (api key invalid: {code})"),
        "rate_limited" => "Tico models: rate limited; retrying after the requested wait (rate_limited)".into(),
        // The company's credit is spent (Tico HQ's billing): bots run on their fallbacks and are back within a minute of a credit.
        "out_of_credit" => {
            "Tico models are paused: this company is out of credit. Your bots use their other models until credit is added (out_of_credit)".into()
        }
        "unknown_model" => "Tico models: this model isn't offered. Choose another in the agent's Model controls (unknown_model)".into(),
        "no_route" => "Tico models: no Tico route for this request (no_route)".into(),
        "upstream_unavailable" => match crate::hosts::edge_summary(text) {
            Some(edge) => format!("Tico models are unavailable, try again: {edge} (upstream_unavailable)"),
            None => "Tico models are unavailable, try again (upstream_unavailable)".into(),
        },
        _ => {
            let said = gateway_said(text).unwrap_or_else(|| "the request can't be sent as it is".into());
            format!("Tico models refused the request as sent: {said} ({code})")
        }
    }
}

pub fn effort_for(effort: Option<&str>) -> &'static str {
    match effort.unwrap_or_default().trim().to_lowercase().as_str() {
        "high" => "high",
        "xhigh" | "max" => "max",
        _ => "low",
    }
}

fn first(u: &Value, keys: &[&str]) -> i64 {
    keys.iter()
        .map(|k| int_of(&u[*k]))
        .find(|v| *v != 0)
        .unwrap_or(0)
}

const INPUT: &[&str] = &[
    "input",
    "input_tokens",
    "inputTokens",
    "prompt_tokens",
    "promptTokens",
];
const OUTPUT: &[&str] = &[
    "output",
    "output_tokens",
    "outputTokens",
    "completion_tokens",
    "completionTokens",
];

/// (input, output, total) from a Pi/OpenRouter usage object.
pub fn usage_tokens(usage: &Value) -> (i64, i64, i64) {
    let (inp, out) = (first(usage, INPUT), first(usage, OUTPUT));
    let total = first(usage, &["total", "total_tokens", "totalTokens"]);
    (inp, out, if total != 0 { total } else { inp + out })
}

/// {input, cached, cache_write, output} for one assistant message: Pi keeps cache reads and writes apart from
/// `input`; the meter counts them all as input, the reads also as cached and the writes also as cache writes.
pub fn usage_increment(usage: &Value) -> Value {
    let read = first(usage, &["cacheRead", "cache_read", "cachedTokens"]);
    let write = first(usage, &["cacheWrite", "cache_write"]);
    let inp = first(usage, INPUT) + read + write;
    let out = first(usage, OUTPUT);
    // One assistant message is one model request, so the server prices a long prompt on its own (Tico Low).
    json!({"input": inp, "cached": read, "cache_write": write, "output": out, "requests": [[inp - read, read, out]]})
}

/// The run's granted key; outside a turn (no bot environment) also the machine's, as local diagnostics read it.
pub fn openrouter_key(env: &Env, local: bool) -> String {
    let process = if local {
        std::env::var("OPENROUTER_API_KEY").ok()
    } else {
        None
    };
    if let Some(v) = [env.get("OPENROUTER_API_KEY").cloned(), process]
        .into_iter()
        .flatten()
        .find(|v| !v.trim().is_empty())
    {
        return v.trim().to_string();
    }
    if !local {
        return String::new();
    }
    let root = PathBuf::from(env.get("HUB_WORKSPACE").cloned().unwrap_or_default());
    crate::signin::read_env(&root.join("secrets").join("_shared.env"))
        .get("OPENROUTER_API_KEY")
        .map(|v| v.trim_matches(|c| c == '\'' || c == '"').to_string())
        .unwrap_or_default()
}

/// Whether a bot on pi signs in with its own OPENROUTER_API_KEY grant. A Tico model signs in with the company's gateway
/// key, which the server hands its run.
pub fn needs_grant(config: &Value) -> bool {
    !is_gateway(config["model"].as_str())
}

/// The pi runtime's sign-in: an OPENROUTER_API_KEY grant for every bot that runs on it. The runtime is "missing" while
/// one lacks it; each bot's own row says whether it is ready (`hosts::bot_key_problem`).
pub fn sign_in(assignments: &[Value]) -> (&'static str, String) {
    let mut missing: Vec<String> = assignments
        .iter()
        .filter(|r| r["config"]["runtime"] == "pi")
        .filter(|r| needs_grant(&r["config"]))
        .map(|r| text_of(&r["bot"]))
        .filter(|bot| !crate::hosts::grants::has_grant(bot, "OPENROUTER_API_KEY"))
        .collect();
    missing.sort();
    if missing.is_empty() {
        ("ready", "OpenRouter API key configured".into())
    } else {
        (
            "missing",
            format!("OpenRouter API key grant required ({})", missing.join(", ")),
        )
    }
}

/// `<workspace>/runtime/pi-sessions/<bot>`, made on first use (the bot user's, when isolated).
pub fn session_dir(bot: &str, settings: &Settings) -> PathBuf {
    let root = settings
        .env
        .get("HUB_WORKSPACE")
        .filter(|w| !w.is_empty())
        .cloned()
        .unwrap_or_else(|| {
            if settings.cwd.is_empty() {
                ".".into()
            } else {
                settings.cwd.clone()
            }
        });
    let path = PathBuf::from(root)
        .join("runtime")
        .join("pi-sessions")
        .join(if bot.is_empty() { "pi" } else { bot });
    let _ = crate::isolation::mkdir(&path, 0o777);
    // A leased turn user writes here through the shared group; the supervisor's umask left it owner-writable only,
    // and earlier threads' session files may be owner-only too.
    if settings.identity.is_some() {
        if let Err(e) = crate::turn_users::share_workspace_blocking(std::slice::from_ref(&path)) {
            crate::util::log(&format!("Tico runner: {e}"));
        }
    }
    path
}

/// The last text block in an assistant message after its last tool call.
fn assistant_text(message: &Value) -> String {
    match message {
        Value::String(s) if !s.trim().is_empty() => s.clone(),
        Value::Object(m) => {
            if !matches!(m.get("role"), None | Some(Value::Null))
                && m.get("role") != Some(&json!("assistant"))
            {
                return String::new();
            }
            match m.get("content") {
                Some(Value::String(s)) => s.clone(),
                Some(Value::Array(blocks)) => blocks
                    .iter()
                    .rev()
                    .take_while(|block| block["type"] != "toolCall")
                    .find_map(|b| match b {
                        Value::String(s) if !s.trim().is_empty() => Some(s.clone()),
                        Value::Object(b)
                            if b.get("type").is_none_or(|t| t.is_null() || t == "text")
                                && truthy(b.get("text")) =>
                        {
                            Some(text_of(&b["text"]))
                        }
                        _ => None,
                    })
                    .unwrap_or_default(),
                _ => String::new(),
            }
        }
        _ => String::new(),
    }
}

/// A thread pi has run or will run: its bot and settings, and whether pi has its session.
#[derive(Clone)]
pub struct Thread {
    pub bot: String,
    pub settings: Settings,
    /// The harness has this session (Pi's `session` event; a resumed thread).
    pub started: bool,
}

/// What one turn's lines have said so far.
#[derive(Default)]
pub struct Turn {
    pub reply: String,
    pub error: String,
    /// The harness said the turn is over (Pi `agent_end`).
    pub ended: bool,
    /// The harness confirmed its session (the thread is `started` from now on).
    pub session: bool,
    /// The harness compacted the session during this turn (Pi's `compaction_end` with a result).
    pub compacted: bool,
    /// The session's size after the turn's newest model request, when the wire says (Host::context_tokens).
    pub context: Option<i64>,
    /// Events to emit, as (kind, fields).
    pub out: Vec<(&'static str, Value)>,
    /// What the wire keeps between lines of one turn.
    pub extra: Value,
}

impl Turn {
    pub fn emit(&mut self, kind: &'static str, fields: Value) {
        self.out.push((kind, fields));
    }
}

pub struct Pi;

impl Pi {
    fn argv(cmd: &[String], thread_id: &str, t: &Thread, effort: Option<&str>) -> Vec<String> {
        let s = &t.settings;
        let mut argv = cmd.to_vec();
        let gateway = is_gateway(s.model.as_deref());
        let model = if gateway {
            s.model.clone().unwrap_or_default().trim().to_string()
        } else {
            model_for(s.model.as_deref())
        };
        argv.extend(
            [
                "--mode",
                "rpc",
                "--provider",
                if gateway { GATEWAY_PROVIDER } else { PROVIDER },
                "--model",
                &model,
                "--thinking",
                effort_for(effort.or(s.effort.as_deref())),
                "--tools",
                TOOLS,
                "--session-id",
                thread_id,
                "--session-dir",
                &session_dir(&t.bot, s).display().to_string(),
                "--approve",
            ]
            .map(String::from),
        );
        if let Some(dir) = &s.company_skills {
            let skills = crate::company_skills::skills_root(Path::new(dir));
            argv.extend(["--skill".to_string(), skills.display().to_string()]);
        }
        argv
    }

    fn env(settings: &Settings) -> Env {
        let mut env = super::bot_env(settings);
        super::fill_home(&mut env);
        if is_gateway(settings.model.as_deref()) {
            if let Some(dir) = gateway_agent_dir(settings, &env) {
                env.insert("PI_CODING_AGENT_DIR".into(), dir.display().to_string());
            }
            bypass_proxy_for_loopback(&mut env);
            return env;
        }
        let key = openrouter_key(&env, settings.env.is_empty());
        if !key.is_empty() {
            env.insert("OPENROUTER_API_KEY".into(), key);
        }
        match agent_dir(settings, &env) {
            Some(dir) => {
                env.insert("PI_CODING_AGENT_DIR".into(), dir.display().to_string());
            }
            None => crate::util::log("Tico runner: pi's agent folder could not be written, so this turn has no MCP servers"),
        }
        env
    }

    fn on_event(msg: &Value, turn: &mut Turn) {
        let Some(m) = msg.as_object() else { return };
        match m.get("type").and_then(|t| t.as_str()).unwrap_or_default() {
            "session" if truthy(m.get("id")) => turn.session = true,
            "message_update" => {
                let ev = &msg["assistantMessageEvent"];
                if ev["type"] == "text_delta" && truthy(ev.get("delta")) {
                    turn.emit("delta", json!({"text": ev["delta"], "delta_kind": "text"}));
                }
                if truthy(m.get("usage")) {
                    let (inp, out, total) = usage_tokens(&msg["usage"]);
                    if total != 0 {
                        turn.emit(
                            "tokens",
                            json!({"input": inp, "output": out, "total": total}),
                        );
                    }
                }
            }
            "message_end" => {
                let done = &msg["message"];
                let gateway = done["provider"] == GATEWAY_PROVIDER;
                if gateway {
                    turn.extra["gateway"] = json!(true);
                }
                let failed = done["role"] == "assistant"
                    && done["stopReason"] == "error"
                    && truthy(done.get("errorMessage"));
                let partial = if failed {
                    assistant_text(done)
                } else {
                    String::new()
                };
                if failed && gateway && !partial.trim().is_empty() {
                    // The Gateway's stream broke after it began: the reply keeps what came, and says it was cut off.
                    let said = plain_error(&text_of(&done["errorMessage"]));
                    turn.reply = format!(
                        "{}\n\n(Tico models cut this reply off: {said})",
                        partial.trim_end()
                    );
                    turn.emit("message", json!({"text": turn.reply, "final": false}));
                    turn.extra["cut_off"] = json!(true);
                    return;
                }
                if failed {
                    // A model call that failed (the Gateway's cap, a refused key): pi ends the message with its error.
                    let text = text_of(&done["errorMessage"]);
                    if gateway {
                        turn.extra["failure_code"] = json!(gateway_failure_status(&text));
                    }
                    turn.error = if gateway { plain_error(&text) } else { text };
                    turn.extra["model_error"] = json!(true);
                }
                // A refused call used nothing: no zero count, so a turn that did nothing else still reads as having done nothing.
                let nothing = failed && gateway && usage_tokens(&done["usage"]).2 == 0;
                if done["role"] == "assistant" && done["usage"].is_object() && !nothing {
                    // One assistant message ends once, so this is where its tokens are counted.
                    let (inp, out, total) = usage_tokens(&done["usage"]);
                    turn.emit("tokens", json!({"input": inp, "output": out, "total": total, "usage": usage_increment(&done["usage"])}));
                    // Each message is one request, so the newest one's prompt and reply are the session's size.
                    let usage = usage_increment(&done["usage"]);
                    turn.context = Some(int_of(&usage["input"]) + int_of(&usage["output"]));
                }
                let text = assistant_text(done);
                if !text.is_empty() {
                    turn.reply = text.clone();
                    turn.emit("message", json!({"text": text, "final": false}));
                }
            }
            "turn_end" => {
                let text = assistant_text(&msg["message"]);
                if !text.is_empty() && !truthy(turn.extra.get("cut_off")) {
                    turn.reply = text;
                }
            }
            "error" => {
                let err = [m.get("error"), m.get("message")]
                    .into_iter()
                    .flatten()
                    .find(|v| truthy(Some(v)))
                    .cloned()
                    .unwrap_or(json!("pi error"));
                let text = match &err {
                    Value::Object(e) => e
                        .get("message")
                        .filter(|v| truthy(Some(v)))
                        .map(text_of)
                        .unwrap_or_else(|| err.to_string()),
                    other => text_of(other),
                };
                turn.error = if truthy(turn.extra.get("gateway")) {
                    plain_error(&text)
                } else {
                    text
                };
            }
            "agent_end" => turn.ended = true,
            // pi compacted the session (threshold, overflow or /compact); an aborted or failed one has no result.
            "compaction_end" if truthy(m.get("result")) => turn.compacted = true,
            kind @ ("tool_execution_start" | "tool_execution_end") => {
                if kind == "tool_execution_start" {
                    turn.reply.clear();
                }
                let name = m
                    .get("toolName")
                    .filter(|v| truthy(Some(v)))
                    .cloned()
                    .unwrap_or(json!(""));
                turn.emit("tool", json!({"name": name, "tool": name, "phase": kind}));
            }
            _ => {}
        }
    }
}

/// SIGTERM, then SIGKILL this long after, for a pi that is stopped.
const STOP_GRACE: Duration = Duration::from_secs(5);
/// How long the output of a pi that has exited is still read when a program it left running holds the pipe open.
const HELD_OUTPUT_GRACE: Duration = Duration::from_secs(1);
/// How long an interrupted turn has to settle after its `abort` before its pi is stopped (a second in tests, so one
/// can see the fallback stop a turn).
const ABORT_GRACE: Duration = Duration::from_secs(if cfg!(test) { 1 } else { 10 });
/// How long a command's own reply (`steer`) is waited for.
const ASK_TIMEOUT: Duration = Duration::from_secs(120);
/// How long a Stop waits for pi to hand back its queue before it aborts anyway (T3 Code waits 2 seconds).
const CLEAR_TIMEOUT: Duration = Duration::from_secs(2);

/// pi processes kept between turns (Runner::pi), one per thread, each with a folder of its own under `dir` for the
/// token file it reads HUB_TOKEN from (`tico-file:`, crate::warm): written with each attempt's token, blanked when the
/// attempt ends. A host takes a thread's process for its attempt and gives it back at `release`. A process is stopped
/// after IDLE unused, when more than `limit` are kept (oldest first), and when the runner stops.
///
/// A process that runs as a leased turn user (a Gateway turn's, Docker) is kept with that user and its relay (`Held`),
/// for the bot's next turn in the same conversation (`owner`): `reclaim` hands them to that attempt before it takes a
/// user of its own, and a turn that finds no user free has the oldest such process stopped and its user returned
/// (`evict`).
pub struct Pool {
    dir: PathBuf,
    limit: usize,
    idle: Duration,
    kept: Mutex<HashMap<String, Kept>>,
    /// Background `Kept::end` tasks (`end_later`), joined on `prune(true)`.
    ending: Mutex<Vec<tokio::task::JoinHandle<()>>>,
}

/// What a leased attempt leaves with its kept pi: its turn user and its Gateway relay, paused between turns.
#[derive(Default)]
pub struct Held {
    pub user: Option<crate::turn_users::Lease>,
    pub relay: Option<crate::gateway_relay::Relay>,
}

impl Held {
    fn is_empty(&self) -> bool {
        self.user.is_none() && self.relay.is_none()
    }

    /// The relay stopped (its token no longer opens anything), then the user cleaned and returned to the turn-user pool.
    pub(crate) async fn end(self) {
        if let Some(mut relay) = self.relay {
            relay.stop().await;
        }
        if let Some(mut user) = self.user {
            user.permit_reuse();
            let _ = tokio::task::spawn_blocking(move || drop(user)).await;
        }
    }
}

struct Kept {
    proc: Arc<Proc>,
    used: Instant,
    /// The bot and conversation whose attempts may reclaim `held`.
    owner: String,
    held: Held,
}

impl Kept {
    async fn end(self) {
        self.proc.stop(None).await;
        self.held.end().await;
    }
}

impl Pool {
    pub fn new(dir: PathBuf, limit: usize) -> Pool {
        Pool {
            dir,
            limit,
            idle: crate::warm::IDLE,
            kept: Mutex::new(HashMap::new()),
            ending: Mutex::new(Vec::new()),
        }
    }

    fn kept(&self) -> std::sync::MutexGuard<'_, HashMap<String, Kept>> {
        self.kept.lock().unwrap_or_else(|p| p.into_inner())
    }

    /// The thread's kept process; one still holding a user and relay no attempt reclaimed is stopped instead.
    async fn take(&self, thread: &str) -> Option<Arc<Proc>> {
        let kept = self.kept().remove(thread)?;
        if kept.held.is_empty() {
            return Some(kept.proc);
        }
        kept.end().await;
        None
    }

    async fn keep(&self, thread: String, owner: String, proc: Arc<Proc>, held: Held) {
        proc.lease.lend("");
        if let Some(relay) = &held.relay {
            relay.pause().await;
        }
        let gone: Vec<Kept> = {
            let mut kept = self.kept();
            // A process on this user from a thread the conversation has left goes, as does an older one on the thread.
            let left: Vec<String> = kept
                .iter()
                .filter(|(_, k)| !held.is_empty() && k.owner == owner)
                .map(|(t, _)| t.clone())
                .collect();
            let mut gone: Vec<Kept> = left.iter().filter_map(|t| kept.remove(t)).collect();
            gone.extend(kept.insert(
                thread,
                Kept {
                    proc,
                    used: Instant::now(),
                    owner,
                    held,
                },
            ));
            gone
        };
        for k in gone {
            k.end().await;
        }
        self.prune(false).await;
    }

    /// The turn user and relay kept with `owner`'s process, for its next attempt; the process stays for its host.
    pub fn reclaim(&self, owner: &str) -> Option<Held> {
        let mut kept = self.kept();
        let k = kept
            .values_mut()
            .find(|k| k.owner == owner && !k.held.is_empty() && k.proc.alive())?;
        k.used = Instant::now();
        Some(std::mem::take(&mut k.held))
    }

    /// Stop the longest-idle process holding a turn user, returning the user; false when none does.
    pub async fn evict(&self) -> bool {
        let oldest = {
            let mut kept = self.kept();
            let thread = kept
                .iter()
                .filter(|(_, k)| !k.held.is_empty())
                .min_by_key(|(_, k)| k.used)
                .map(|(t, _)| t.clone());
            thread.and_then(|t| kept.remove(&t))
        };
        let Some(oldest) = oldest else { return false };
        oldest.end().await;
        true
    }

    /// Stop the longest-idle process, whatever it holds, off the caller's path: memory is short and a turn waits for it.
    pub fn end_oldest(&self) -> bool {
        let oldest = {
            let mut kept = self.kept();
            let thread = kept
                .iter()
                .min_by_key(|(_, k)| k.used)
                .map(|(t, _)| t.clone());
            thread.and_then(|t| kept.remove(&t))
        };
        let Some(oldest) = oldest else { return false };
        self.end_later(oldest);
        true
    }

    fn end_later(&self, k: Kept) {
        let mut ending = self.ending.lock().unwrap_or_else(|p| p.into_inner());
        ending.retain(|h| !h.is_finished());
        ending.push(tokio::spawn(k.end()));
    }

    /// Stop the processes past their idle time, dead, or over the limit (oldest first); every one with `close`.
    pub async fn prune(&self, close: bool) {
        let stopping: Vec<Kept> = {
            let mut kept = self.kept();
            let mut idle: Vec<(String, Instant)> =
                kept.iter().map(|(k, e)| (k.clone(), e.used)).collect();
            idle.sort_by_key(|(_, used)| *used);
            let mut out = vec![];
            for (thread, used) in idle {
                if close
                    || kept.len() > self.limit
                    || used.elapsed() >= self.idle
                    || !kept[&thread].proc.alive()
                {
                    out.extend(kept.remove(&thread));
                }
            }
            out
        };
        for k in stopping {
            // A turn user's cleanup sweeps its files: off the runner's tick, but awaited when the runner stops.
            if close || k.held.is_empty() {
                k.end().await
            } else {
                self.end_later(k);
            }
        }
        if close {
            let handles =
                std::mem::take(&mut *self.ending.lock().unwrap_or_else(|p| p.into_inner()));
            for h in handles {
                let _ = h.await;
            }
        }
    }

    /// A new folder for one process's token file (crate::warm).
    fn home(&self) -> Result<PathBuf, String> {
        crate::warm::folder(&self.dir)
    }
}

/// A running `pi --mode rpc`: its stdin, how to stop it, and what its lines have said (`Live`).
struct Proc {
    /// What it was started with (`fingerprint`): a turn that would start it differently starts a new one.
    key: String,
    /// The scope it was started in where turns are limited (crate::turn_limits::launch_unit): the attempt that
    /// started it names that scope, and a later attempt that takes it asks by this.
    unit: Option<String>,
    stdin: mpsc::UnboundedSender<String>,
    stopper: super::Stopper,
    exited: watch::Receiver<bool>,
    /// Its token file, in a folder of its own that goes with it; a stop gives it STOP_GRACE once the file is blanked.
    lease: crate::warm::LeaseToken,
    /// The leased turn user it runs as, who alone (with this runner) reads its token file.
    identity: Option<(u32, u32)>,
    /// The events of the host holding it, for the process's stderr; none while the pool holds it.
    sink: super::StderrSink,
    stderr: crate::run_diagnostics::Stderr,
    /// How to know what its commands leave running, stopped once it has ended (`stop`). None for a leased turn user's:
    /// everything that user runs is ended when it is handed back (crate::turn_users).
    sweep: Mutex<Option<turn_sweep::Turn>>,
    _live_mark: turn_sweep::LiveMark,
    live: Mutex<Live>,
}

#[derive(Default)]
struct Live {
    run: Option<Run>,
    asks: HashMap<String, oneshot::Sender<Value>>,
    /// The steering and follow-up messages pi holds (its last `queue_update`).
    queued: Vec<String>,
    thinking: String,
    /// The process has exited and given up its turn: none starts on it.
    dead: bool,
}

/// The Tico turn a process runs: a prompt (and what was steered in after its last model call), or a compaction.
struct Run {
    host: PiHost,
    thread: String,
    turn: String,
    /// The id of the command that started it, whose reply says whether it did.
    ask: String,
    state: Turn,
    compact: bool,
    confirmed: bool,
    aborted: bool,
    _running: Option<turn_sweep::Running>,
}

/// Error string returned by `Proc::ask_when` when the precondition no longer holds under `Proc::live`.
const TURN_ENDED: &str = "the turn has ended";

impl Proc {
    fn live(&self) -> std::sync::MutexGuard<'_, Live> {
        self.live.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn alive(&self) -> bool {
        !*self.exited.borrow() && !self.live().dead
    }

    fn send(&self, command: Value) -> bool {
        self.stdin.send(command.to_string() + "\n").is_ok()
    }

    fn running(live: &Live, turn: &str) -> bool {
        live.run.as_ref().is_some_and(|r| r.turn == turn)
    }

    /// `send`, only while `turn` is the one running here (as `ask_within` with `during`).
    fn send_during(&self, turn: &str, command: Value) -> bool {
        let live = self.live();
        Self::running(&live, turn) && self.send(command)
    }

    /// `command` with an id of its own, and pi's reply to it within `wait`; with `during`, sent only while that turn is
    /// the one running here, checked under the lock a new turn starts under, so it never reaches the turn after it.
    async fn ask_within(
        &self,
        command: Value,
        wait: Duration,
        during: Option<&str>,
    ) -> Result<Value, String> {
        self.ask_when(command, wait, |live| {
            during.is_none_or(|t| Self::running(live, t))
        })
        .await
    }

    /// `ask_within`, sent only while `allow` holds under `self.live()`.
    async fn ask_when(
        &self,
        mut command: Value,
        wait: Duration,
        allow: impl FnOnce(&Live) -> bool,
    ) -> Result<Value, String> {
        let id = uuid::Uuid::new_v4().to_string();
        command["id"] = json!(id);
        let (tx, rx) = oneshot::channel();
        {
            let mut live = self.live();
            if !allow(&live) {
                return Err(TURN_ENDED.into());
            }
            live.asks.insert(id.clone(), tx);
            if !self.send(command) {
                live.asks.remove(&id);
                return Err("pi is not running".into());
            }
        }
        match tokio::time::timeout(wait, rx).await {
            Ok(Ok(reply)) => Ok(reply),
            Ok(Err(_)) => Err("pi exited".into()),
            Err(_) => {
                self.live().asks.remove(&id);
                Err("pi did not answer".into())
            }
        }
    }

    /// Blank `lease-token`, then SIGTERM (pi ends the tools it started), SIGKILL after STOP_GRACE (or immediately if
    /// blanking failed). pi ends only the commands it still waits for, so what left their process groups is stopped
    /// after it, and named in the diagnostic this returns.
    async fn stop(&self, redactor: Option<Arc<Redactor>>) -> Option<Value> {
        let grace = self.lease.revoke();
        let sweep = self.sweep.lock().unwrap_or_else(|p| p.into_inner()).take();
        if self.alive() {
            // While pi lives its children are still its own: one that cleared its environment is known only by this.
            if let Some(tracking) = sweep.as_ref().and_then(|s| s.tracking.clone()) {
                let _ = tokio::time::timeout(
                    Duration::from_millis(250),
                    tokio::task::spawn_blocking(move || turn_sweep::Tracking::sample(&tracking)),
                )
                .await;
            }
            self.stopper.terminate(grace);
            let mut exited = self.exited.clone();
            let _ =
                tokio::time::timeout(STOP_GRACE + Duration::from_secs(1), exited.wait_for(|e| *e))
                    .await;
        }
        turn_sweep::finish(sweep?, "pi", redactor).await
    }

    async fn read(
        me: Weak<Proc>,
        stdout: Option<tokio::process::ChildStdout>,
        mut exited: oneshot::Receiver<std::io::Result<std::process::ExitStatus>>,
        stderr: crate::run_diagnostics::Stderr,
        done: watch::Sender<bool>,
    ) {
        let mut ended = None;
        if let Some(stdout) = stdout {
            // Records end at LF only: pi's JSON strings may hold other line separators.
            let mut lines = crate::lines::lines(stdout);
            // Once pi has exited, what it wrote is read, but the end of the pipe is waited for only until then: a
            // program it left running may hold the pipe open for as long as it runs.
            let mut until = None;
            loop {
                let line = match until {
                    None => tokio::select! {
                        line = lines.next_bytes() => line,
                        status = &mut exited => {
                            ended = Some(status);
                            until = Some(tokio::time::Instant::now() + HELD_OUTPUT_GRACE);
                            continue;
                        }
                    },
                    Some(at) => match tokio::time::timeout_at(at, lines.next_bytes()).await {
                        Ok(line) => line,
                        Err(_) => break,
                    },
                };
                let Ok(Some(buf)) = line else { break };
                let Some(proc) = me.upgrade() else { break };
                if let Ok(msg) = serde_json::from_slice::<Value>(buf.trim_ascii()) {
                    proc.on_line(&msg);
                }
            }
        }
        let status = match ended {
            Some(status) => status,
            None => exited.await,
        };
        let rc = match status {
            Ok(status) => super::return_code(&status),
            Err(_) => -1,
        };
        stderr.drained().await;
        if let Some(proc) = me.upgrade() {
            let run = {
                let mut live = proc.live();
                live.asks.clear();
                live.dead = true;
                live.run.take()
            };
            if let Some(run) = run {
                run.host.clone().finish(run, Some((rc, stderr.tail())));
            }
        }
        let _ = done.send(true);
    }

    fn on_line(&self, msg: &Value) {
        let kind = msg["type"].as_str().unwrap_or_default();
        let mut live = self.live();
        match kind {
            "response" => {
                let id = text_of(&msg["id"]);
                if let Some(tx) = live.asks.remove(&id) {
                    let _ = tx.send(msg.clone());
                    return;
                }
                let Some(run) = live.run.as_mut().filter(|r| !id.is_empty() && r.ask == id) else {
                    if msg["success"] == false {
                        log(&format!(
                            "pi: {} failed: {}",
                            text_of(&msg["command"]),
                            text_of(&msg["error"])
                        ));
                    }
                    return;
                };
                if msg["success"] != true {
                    let error = text_of(&msg["error"]);
                    run.state.error = if error.is_empty() {
                        format!("pi refused the {}", text_of(&msg["command"]))
                    } else {
                        error
                    };
                    return self.settle(live);
                }
                // A compaction ends at its `compaction_end`; a prompt pi handled itself starts no run.
                if !run.compact {
                    if msg["data"]["disposition"] == "handled" {
                        return self.settle(live);
                    }
                    run.state.session = true;
                }
            }
            // A dialog from an extension waits for its answer: none comes from a turn.
            "extension_ui_request" => {
                if matches!(
                    msg["method"].as_str(),
                    Some("select" | "confirm" | "input" | "editor")
                ) {
                    self.send(json!({"type": "extension_ui_response", "id": msg["id"], "cancelled": true}));
                }
                return;
            }
            "queue_update" => {
                live.queued = ["steering", "followUp"]
                    .iter()
                    .flat_map(|k| msg[*k].as_array().cloned().unwrap_or_default())
                    .map(|m| text_of(&m))
                    .filter(|m| !m.is_empty())
                    .collect();
                return;
            }
            "agent_settled" => {
                let queued = std::mem::take(&mut live.queued);
                let Some(run) = live.run.as_mut().filter(|r| !r.compact) else {
                    return;
                };
                if msg["aborted"] != true && !queued.is_empty() && !run.host.interrupted(&run.turn)
                {
                    // What was steered in after the run's last model call is still pi's: it runs on, in this turn.
                    run.ask = uuid::Uuid::new_v4().to_string();
                    self.send(json!({"type": "clear_queue"}));
                    self.send(
                        json!({"type": "prompt", "id": run.ask, "message": queued.join("\n\n")}),
                    );
                    return;
                }
                run.aborted = msg["aborted"] == true;
                return self.settle(live);
            }
            "compaction_end"
                if msg["reason"] == "manual" && live.run.as_ref().is_some_and(|r| r.compact) =>
            {
                let run = live.run.as_mut().unwrap();
                let (result, error) = (&msg["result"], text_of(&msg["errorMessage"]));
                if result.is_object() || error.contains("Already compacted") {
                    if result["usage"].is_object() {
                        let (input, output, total) = usage_tokens(&result["usage"]);
                        run.state.emit("tokens", json!({"input": input, "output": output, "total": total, "usage": usage_increment(&result["usage"])}));
                    }
                    run.state.context =
                        Some(int_of(&result["estimatedTokensAfter"])).filter(|c| *c > 0);
                    (run.state.compacted, run.state.session) = (true, true);
                } else if msg["aborted"] == true {
                    run.aborted = true;
                } else {
                    run.state.error = if error.is_empty() {
                        "pi could not compact the session".into()
                    } else {
                        error
                    };
                }
                return self.settle(live);
            }
            // RPC mode has no session header; a stray one is not this turn's confirmation.
            "session" => return,
            _ => {}
        }
        if let Some(run) = live.run.as_mut() {
            if kind != "response" {
                Pi::on_event(msg, &mut run.state);
            }
            run.host.clone().flush(run);
        }
    }

    /// The running turn is over: its last events go out from its host.
    fn settle(&self, mut live: std::sync::MutexGuard<'_, Live>) {
        let run = live.run.take();
        drop(live);
        if let Some(run) = run {
            run.host.clone().finish(run, None);
        }
    }
}

impl Drop for Proc {
    fn drop(&mut self) {
        if !self.live().dead {
            self.lease.revoke();
            self.stopper.terminate(Duration::ZERO);
        }
        let _ = std::fs::remove_dir_all(self.lease.folder());
    }
}

/// What a process for this turn would be started with, its effort aside: its command line, environment (the token file
/// and scope stem aside, crate::warm::PER_ATTEMPT), user, groups and folder, and what its agent directory holds.
fn fingerprint(argv: &[String], env: &Env, s: &Settings) -> String {
    let mut argv = argv.to_vec();
    if let Some(at) = argv.iter().position(|a| a == "--thinking") {
        argv.drain(at..(at + 2).min(argv.len()));
    }
    let rest: Env = env
        .iter()
        .filter(|(k, _)| !crate::warm::PER_ATTEMPT.contains(&k.as_str()))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    // A leased user's checkout groups are its process's from the start (crate::checkout_groups).
    let groups = s
        .identity
        .map(|(uid, _)| crate::checkout_groups::granted(uid));
    let text = json!([
        argv,
        rest,
        s.cwd,
        s.identity,
        groups,
        mcp_json(s, env),
        s.compact_at,
        s.gateway_inputs,
        s.gateway_limits
    ])
    .to_string();
    ring::digest::digest(&ring::digest::SHA256, text.as_bytes())
        .as_ref()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

#[derive(Default)]
struct Inner {
    up: bool,
    threads: HashMap<String, Thread>,
    /// The processes this host's attempt holds, by thread.
    procs: HashMap<String, Arc<Proc>>,
    turn: Option<(String, String)>,
    interrupted: HashSet<String>,
    compacted: HashSet<String>,
    context: HashMap<String, i64>,
    /// The attempt's first process came from the pool, already running (an earlier attempt's), not a new one: set
    /// once, so a later turn on the process this attempt started (after `compact_first`, a second hop) stays cold.
    warm: Option<bool>,
}

struct Shared {
    allocation: super::Allocation,
    bot: String,
    cmd: Vec<String>,
    tx: Events,
    pool: Arc<Pool>,
    /// Masks the attempt's secrets in what `reports` says of a command.
    redactor: Mutex<Option<Arc<Redactor>>>,
    /// What this attempt's processes left running and had stopped, until `take_reports`.
    reports: Mutex<Vec<Value>>,
    inner: Mutex<Inner>,
}

/// One attempt's pi: its threads, and the processes it took from the pool for them.
#[derive(Clone)]
pub struct PiHost(Arc<Shared>);

impl PiHost {
    pub fn new(bot: &str, cmd: Vec<String>, tx: Events, pool: Arc<Pool>) -> Self {
        PiHost(Arc::new(Shared {
            allocation: super::Allocation::default(),
            bot: bot.into(),
            cmd,
            tx,
            pool,
            redactor: Mutex::default(),
            reports: Mutex::default(),
            inner: Mutex::new(Inner::default()),
        }))
    }

    pub(super) fn set_attempt(&self, redactor: Option<Arc<Redactor>>) {
        *self.0.redactor.lock().unwrap_or_else(|p| p.into_inner()) = redactor;
    }

    /// The diagnostics of what this attempt's processes left running, once.
    pub(crate) fn take_reports(&self) -> Vec<Value> {
        std::mem::take(&mut *self.0.reports.lock().unwrap_or_else(|p| p.into_inner()))
    }

    /// Stops a process this attempt ran, keeping what it says of the commands it left.
    async fn end(&self, proc: &Proc) {
        let redactor = self
            .0
            .redactor
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .clone();
        if let Some(report) = proc.stop(redactor).await {
            self.0
                .reports
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .push(report);
        }
    }

    /// The scopes of the processes this attempt holds (crate::turn_limits::launch_unit): a kept one is still in the
    /// scope of the attempt that started it.
    pub fn scopes(&self) -> Vec<String> {
        self.inner()
            .procs
            .values()
            .filter_map(|p| p.unit.clone())
            .collect()
    }

    pub fn turn_marks(&self) -> Vec<String> {
        self.inner()
            .procs
            .values()
            .filter_map(|p| p.sweep.lock().unwrap().as_ref().map(|s| s.mark.clone()))
            .collect()
    }

    fn inner(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.0.inner.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn emit(&self, ev: Value) {
        let _ = self.0.tx.send(ev);
    }

    pub fn start(&self) {
        self.inner().up = true;
    }

    pub fn track_allocation(&self, turn: std::sync::Arc<std::sync::atomic::AtomicBool>) {
        self.0.allocation.track(turn);
    }

    pub fn alive(&self) -> bool {
        self.inner().up
    }

    /// Whether this attempt's first process was a pooled one already running (its timings' `warm`).
    pub fn warm(&self) -> bool {
        self.inner().warm.unwrap_or(false)
    }

    /// Stops every process this host holds; a turn still running ends as interrupted.
    pub async fn stop(&self) {
        let procs: Vec<Arc<Proc>> = {
            let mut inner = self.inner();
            inner.up = false;
            if let Some((_, turn)) = inner.turn.clone() {
                inner.interrupted.insert(turn);
            }
            inner.procs.drain().map(|(_, p)| p).collect()
        };
        for p in procs {
            self.end(&p).await;
        }
    }

    /// The attempt is over: after a turn that completed, each process goes back to the pool with its token blanked,
    /// for `owner` (the bot and conversation); any other is stopped. One that runs as a leased turn user goes back only
    /// with `held`, that user and its relay; what no kept process took is handed back.
    pub async fn release(&self, completed: bool, owner: &str, mut held: Held) -> Held {
        let procs: Vec<(String, Arc<Proc>)> = self.inner().procs.drain().collect();
        for (thread, p) in procs {
            // From here what it says goes nowhere: what it wrote until now is this attempt's.
            p.stderr.settle().await;
            p.sink.attach(None);
            if completed
                && p.alive()
                && p.live().run.is_none()
                && (p.identity.is_none() || !held.is_empty())
            {
                self.0
                    .pool
                    .keep(thread, owner.into(), p, std::mem::take(&mut held))
                    .await;
            } else {
                self.end(&p).await;
            }
        }
        held
    }

    pub fn start_thread(&self, settings: &Settings) -> String {
        self.record(&uuid::Uuid::new_v4().to_string(), settings, false)
    }

    pub fn resume_thread(&self, thread_id: &str, settings: &Settings) -> String {
        self.record(thread_id, settings, true)
    }

    fn record(&self, thread_id: &str, settings: &Settings, started: bool) -> String {
        let t = Thread {
            bot: settings.slug.clone(),
            settings: settings.clone(),
            started,
        };
        self.inner().threads.insert(thread_id.into(), t);
        thread_id.into()
    }

    /// A thread this host started, once pi took its first prompt (a resumed one counts as confirmed).
    pub fn confirmed(&self, thread_id: &str) -> Option<String> {
        self.inner()
            .threads
            .get(thread_id)
            .filter(|t| t.started)
            .map(|_| thread_id.to_string())
    }

    /// Whether pi compacted `thread_id`'s session in a turn since this was last asked.
    pub fn compacted(&self, thread_id: &str) -> bool {
        self.inner().compacted.remove(thread_id)
    }

    /// The session's size after `thread_id`'s last turn, once (Host::context_tokens).
    pub fn context_tokens(&self, thread_id: &str) -> Option<i64> {
        self.inner().context.remove(thread_id)
    }

    pub fn active_turn(&self, thread_id: &str) -> Option<String> {
        self.inner()
            .turn
            .as_ref()
            .filter(|(t, _)| t == thread_id)
            .map(|(_, turn)| turn.clone())
    }

    fn interrupted(&self, turn: &str) -> bool {
        self.inner().interrupted.contains(turn)
    }

    /// The pi command, its environment written (its agent directory), for `settings`.
    fn command(
        &self,
        argv: &[String],
        settings: &Settings,
        env: &Env,
    ) -> std::io::Result<tokio::process::Command> {
        if settings.identity.is_some()
            && is_gateway(settings.model.as_deref())
            && !env.contains_key("PI_CODING_AGENT_DIR")
        {
            return Err(std::io::Error::other(
                "cannot prepare the private Tico models configuration",
            ));
        }
        let mut command = super::harness_command(settings.identity, &argv[0]);
        command
            .args(&argv[1..])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .current_dir(&settings.cwd)
            .env_clear()
            .envs(env);
        super::new_group(&mut command);
        Ok(command)
    }

    /// The process a turn's pi starts as, with its stderr going to this host (the Gateway isolation probe).
    #[allow(dead_code)]
    pub(crate) fn launch(
        &self,
        argv: &[String],
        settings: &Settings,
    ) -> std::io::Result<(tokio::process::Child, crate::run_diagnostics::Stderr)> {
        let env = Pi::env(settings);
        let mut child = self.command(argv, settings, &env)?.spawn()?;
        self.0.allocation.mark();
        let stderr = crate::run_diagnostics::Stderr::capture(&mut child, self.0.tx.clone(), &env);
        Ok((child, stderr))
    }

    fn spawn(
        &self,
        argv: &[String],
        settings: &Settings,
        env: &Env,
        key: String,
        lease: crate::warm::LeaseToken,
        thinking: &str,
    ) -> std::io::Result<Arc<Proc>> {
        let mark = uuid::Uuid::new_v4().to_string();
        let mut child = self
            .command(argv, settings, env)?
            .env(MARK_ENV, &mark)
            .spawn()?;
        self.0.allocation.mark();
        let unit = crate::turn_limits::launch_unit(env, child.id());
        let sweep = child
            .id()
            .filter(|_| settings.identity.is_none())
            .map(|pid| {
                let tracking = turn_sweep::Tracking::new(pid);
                #[cfg(target_os = "macos")]
                turn_sweep::Tracking::watch(&tracking);
                let stem = env.get(crate::turn_limits::SCOPE_ENV).map(String::as_str);
                turn_sweep::Turn {
                    mark: mark.clone(),
                    cgroups: crate::turn_limits::scope_dir(stem, pid)
                        .into_iter()
                        .collect(),
                    tracking: Some(tracking),
                    ..Default::default()
                }
            });
        let sink = super::StderrSink::default();
        let stderr = crate::run_diagnostics::Stderr::capture_with(&mut child, sink.sender(), env);
        log(&format!(
            "pi[{}]: started pid {}",
            self.0.bot,
            child.id().map_or("?".into(), |p| p.to_string())
        ));
        let stdout = child.stdout.take();
        let mut stdin = child.stdin.take();
        let (lines, mut rx) = mpsc::unbounded_channel::<String>();
        tokio::spawn(async move {
            while let Some(line) = rx.recv().await {
                let Some(s) = stdin.as_mut() else { break };
                if s.write_all(line.as_bytes()).await.is_err() || s.flush().await.is_err() {
                    break;
                }
            }
        });
        #[cfg(target_os = "macos")]
        let before_reap = sweep
            .as_ref()
            .and_then(|s| s.tracking.clone())
            .map(|tracking| move || turn_sweep::Tracking::sample_before_reap(&tracking));
        #[cfg(not(target_os = "macos"))]
        let before_reap = None::<fn()>;
        let (stopper, exited) = super::own_with_before_reap(child, before_reap);
        let (done, dead) = watch::channel(false);
        let live = Live {
            thinking: thinking.into(),
            ..Default::default()
        };
        let proc = Arc::new(Proc {
            key,
            unit,
            stdin: lines,
            stopper,
            exited: dead,
            lease,
            identity: settings.identity,
            sink,
            stderr: stderr.clone(),
            sweep: Mutex::new(sweep),
            _live_mark: turn_sweep::LiveMark::new(&mark),
            live: Mutex::new(live),
        });
        tokio::spawn(Proc::read(
            Arc::downgrade(&proc),
            stdout,
            exited,
            stderr,
            done,
        ));
        Ok(proc)
    }

    /// The thread's process for this turn: the one this attempt or the pool holds when it was started as this turn
    /// would start it, else a new one on the same session.
    async fn process(
        &self,
        thread_id: &str,
        t: &Thread,
        thinking: &str,
    ) -> Result<Arc<Proc>, String> {
        let argv = Pi::argv(&self.0.cmd, thread_id, t, Some(thinking));
        let mut env = Pi::env(&t.settings);
        let key = fingerprint(&argv, &env, &t.settings);
        let token = env.get("HUB_TOKEN").cloned().unwrap_or_default();
        let held = self.inner().procs.remove(thread_id);
        let (held, pooled) = match held {
            Some(p) => (Some(p), false),
            None => {
                let p = self.0.pool.take(thread_id).await;
                let pooled = p.is_some();
                (p, pooled)
            }
        };
        if let Some(p) = held {
            if p.key == key && p.alive() {
                self.0.allocation.mark();
                if pooled {
                    // What it said for an earlier attempt, or while the pool held it, is not this one's.
                    p.stderr.settle().await;
                    p.stderr.clear();
                }
                p.lease.lend(&token);
                let up = {
                    let mut inner = self.inner();
                    if inner.up {
                        inner.procs.insert(thread_id.into(), p.clone());
                        inner.warm.get_or_insert(pooled);
                        true
                    } else {
                        false
                    }
                };
                if !up {
                    self.end(&p).await;
                    return Err("pi host is not running".into());
                }
                return Ok(p);
            }
            if pooled {
                // What an earlier turn's commands left is not this turn's to report.
                p.stop(None).await;
            } else {
                self.end(&p).await;
            }
        }
        if !self.inner().up {
            return Err("pi host is not running".into());
        }
        let home = self.0.pool.home()?;
        let lease = crate::warm::LeaseToken::new(home.clone(), t.settings.identity, STOP_GRACE);
        lease.lend(&token);
        env.insert("HUB_TOKEN".into(), lease.hub_token());
        let proc = match self.spawn(&argv, &t.settings, &env, key, lease, thinking) {
            Ok(p) => p,
            Err(e) => {
                let _ = std::fs::remove_dir_all(&home);
                return Err(e.to_string());
            }
        };
        let up = {
            let mut inner = self.inner();
            if inner.up {
                inner.procs.insert(thread_id.into(), proc.clone());
                inner.warm.get_or_insert(false);
                true
            } else {
                false
            }
        };
        if !up {
            self.end(&proc).await;
            return Err("pi host is not running".into());
        }
        Ok(proc)
    }

    pub async fn start_turn(
        &self,
        thread_id: &str,
        text: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        self.begin(thread_id, Some(text), effort).await
    }

    /// Compacts the thread's session (`compact_first`, `/compact`): a turn that ends at pi's `compaction_end`.
    pub async fn compact(
        &self,
        thread_id: &str,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        self.begin(thread_id, None, effort).await
    }

    async fn begin(
        &self,
        thread_id: &str,
        text: Option<&str>,
        effort: Option<&str>,
    ) -> Result<String, HostError> {
        let turn = uuid::Uuid::new_v4().to_string();
        let mut t = {
            let mut inner = self.inner();
            if !inner.up {
                return Err(failed("pi host is not running"));
            }
            if inner.turn.is_some() {
                return Err(failed("pi host already has a turn running"));
            }
            let t = inner
                .threads
                .get(thread_id)
                .cloned()
                .ok_or_else(|| failed(format!("unknown pi thread {thread_id}")))?;
            inner.turn = Some((thread_id.into(), turn.clone()));
            t
        };
        if t.bot.is_empty() {
            t.bot = self.0.bot.clone();
        }
        let thinking = effort_for(effort.or(t.settings.effort.as_deref()));
        let proc = match self.process(thread_id, &t, thinking).await {
            Ok(p) => p,
            Err(e) => {
                self.inner().turn = None;
                return Err(failed(format!("could not start pi: {e}")));
            }
        };
        self.emit(event(
            "status",
            Some(thread_id),
            None,
            json!({"state": "active"}),
        ));
        let mut live = proc.live();
        if live.thinking != thinking {
            proc.send(json!({"type": "set_thinking_level", "level": thinking}));
            live.thinking = thinking.into();
        }
        let ask = uuid::Uuid::new_v4().to_string();
        proc.sink.attach(Some(self.0.tx.clone()));
        live.queued.clear();
        let state = Turn::default();
        let running = proc
            .sweep
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .as_ref()
            .and_then(|s| turn_sweep::Running::new(&s.mark, s.tracking.clone()));
        live.run = Some(Run {
            host: self.clone(),
            thread: thread_id.into(),
            turn: turn.clone(),
            ask: ask.clone(),
            state,
            compact: text.is_none(),
            confirmed: false,
            aborted: false,
            _running: running,
        });
        let command = match text {
            Some(text) => json!({"type": "prompt", "id": ask, "message": text}),
            None => json!({"type": "compact", "id": ask}),
        };
        // A process that has exited gives up no turn of its own: this one fails here.
        if live.dead || !proc.send(command) {
            if let Some(run) = live.run.take() {
                drop(live);
                self.finish(run, Some((-1, String::new())));
            }
        }
        Ok(turn)
    }

    /// The running turn's new events, and its thread confirmed once pi took its prompt.
    fn flush(&self, run: &mut Run) {
        if std::mem::take(&mut run.state.session) && !std::mem::replace(&mut run.confirmed, true) {
            if let Some(t) = self.inner().threads.get_mut(&run.thread) {
                t.started = true;
            }
            // A new thread is saved, and the one it replaces let go, only now (execute.rs Fresh).
            self.emit(event(
                "thread_confirmed",
                Some(&run.thread),
                Some(&run.turn),
                json!({}),
            ));
        }
        for (kind, fields) in run.state.out.drain(..) {
            self.emit(event(kind, Some(&run.thread), Some(&run.turn), fields));
        }
    }

    /// The turn's last events; `exit` is the process's return code and stderr when it ended the turn by exiting.
    fn finish(&self, mut run: Run, exit: Option<(i32, String)>) {
        self.flush(&mut run);
        let (tid, turn, state) = (run.thread.as_str(), run.turn.as_str(), &run.state);
        let interrupted = {
            let mut inner = self.inner();
            if inner.turn.as_ref().is_some_and(|(_, t)| t == turn) {
                inner.turn = None;
            }
            if state.compacted {
                inner.compacted.insert(tid.into());
            }
            if let Some(context) = state.context.filter(|c| *c > 0) {
                inner.context.insert(tid.into(), context);
            }
            inner.interrupted.contains(turn)
        };
        let model_error = truthy(state.extra.get("model_error"));
        if interrupted {
            self.emit(event(
                "turn_completed",
                Some(tid),
                Some(turn),
                json!({"status": "interrupted"}),
            ));
        } else if let Some((rc, stderr)) = exit {
            let error = if state.error.is_empty() {
                crate::run_diagnostics::process_reason(rc, &stderr)
            } else {
                state.error.clone()
            };
            self.emit(event("turn_failed", Some(tid), Some(turn), json!({"error": error, "limit": is_limit(&error), "exit_code": rc, "process_exit": true})));
        } else if !model_error && state.error.is_empty() && !run.aborted {
            if !state.reply.is_empty() {
                self.emit(event(
                    "message",
                    Some(tid),
                    Some(turn),
                    json!({"text": state.reply, "final": true}),
                ));
            }
            self.emit(event(
                "turn_completed",
                Some(tid),
                Some(turn),
                json!({"status": "completed"}),
            ));
        } else {
            let error = if state.error.is_empty() {
                "pi stopped the turn before it ended".to_string()
            } else {
                state.error.clone()
            };
            let mut fields = json!({"error": error, "limit": is_limit(&error)});
            if let Some(code) = state.extra["failure_code"].as_str() {
                fields["code"] = json!(code);
                fields["class"] = json!(if code == "api_error_429" {
                    super::failure::USAGE_LIMIT
                } else {
                    super::failure::PERMISSION_ERROR
                });
            }
            self.emit(event("turn_failed", Some(tid), Some(turn), fields));
        }
        self.emit(event("status", Some(tid), None, json!({"state": "idle"})));
    }

    /// `clear_queue`, then `abort`, and the process stopped if the turn has not settled CLEAR_TIMEOUT + ABORT_GRACE
    /// after the Stop: that fallback is armed first, so it holds when the caller stops waiting on the clear (a drain
    /// drops the drive) or the abort cannot be sent. pi before
    /// 0.86 starts what it still has queued as soon as an abort lands, so a Stop takes the queued messages out first,
    /// as T3 Code does, and hands back the ones pi had not read. Each goes to pi only while this turn still runs there:
    /// one that settled meanwhile may already have handed its process to the next turn.
    pub async fn interrupt(&self, turn_id: &str) -> Vec<String> {
        let proc = {
            let mut inner = self.inner();
            let Some((tid, _)) = inner.turn.clone().filter(|(_, t)| t == turn_id) else {
                return vec![];
            };
            inner.interrupted.insert(turn_id.into());
            inner.procs.get(&tid).cloned()
        };
        let Some(proc) = proc else { return vec![] };
        tokio::spawn({
            let (proc, turn) = (proc.clone(), turn_id.to_string());
            async move {
                tokio::time::sleep(CLEAR_TIMEOUT + ABORT_GRACE).await;
                // Decided and done under the process's lock, which a next turn takes to start: never its lease.
                let live = proc.live();
                if live.run.as_ref().is_some_and(|r| r.turn == turn) {
                    proc.stopper.terminate(proc.lease.revoke());
                }
                drop(live);
            }
        });
        let reply = proc
            .ask_within(json!({"type": "clear_queue"}), CLEAR_TIMEOUT, Some(turn_id))
            .await
            .unwrap_or_default();
        proc.send_during(turn_id, json!({"type": "abort"}));
        cleared_texts(&reply)
    }

    /// A message for the running turn, as pi's `steer`. Refused (the runner gives it the next turn) when the turn is
    /// over, being stopped, a compaction, or ended before pi read the message in, which is then taken back out of pi's
    /// queue.
    pub async fn steer(&self, thread_id: &str, turn_id: &str, text: &str) -> Result<(), HostError> {
        let refused = || HostError::SteerRefused("the pi turn has ended".into());
        // Under the process's lock (then the host's, the order pi's reader takes them), where a Stop marks its turn
        // before it sends its `clear_queue`: a steer goes in ahead of that clear or not at all. A Stop is clearing
        // pi's queue: a message put in after it could start a turn after the abort.
        let steerable = |live: &Live| {
            live.run
                .as_ref()
                .is_some_and(|r| r.turn == turn_id && !r.compact)
                && !self.interrupted(turn_id)
        };
        let running = |p: &Proc| steerable(&p.live());
        // Never with the host's lock held: pi's reader takes the process's lock, then the host's.
        let proc = self.inner().procs.get(thread_id).cloned();
        let proc = proc.filter(|p| running(p)).ok_or_else(refused)?;
        let reply = proc
            // Checked again where it is sent: the turn can end, or a compaction start, since `running`.
            .ask_when(
                json!({"type": "steer", "message": text}),
                ASK_TIMEOUT,
                steerable,
            )
            .await
            .map_err(|e| {
                if e == TURN_ENDED {
                    refused()
                } else {
                    failed(format!("pi took no steer: {e}"))
                }
            })?;
        if reply["success"] != true {
            return Err(failed(format!(
                "pi refused the message: {}",
                text_of(&reply["error"])
            )));
        }
        if !running(&proc) {
            // The turn ended as pi took it: still in pi's queue, it is the next turn's; gone from it, pi read it in.
            // Only clear when no newer turn has started on this process: otherwise `clear_queue` would wipe the newer
            // turn's queue.
            let cleared = match proc
                .ask_when(json!({"type": "clear_queue"}), ASK_TIMEOUT, |live| {
                    live.run.is_none()
                })
                .await
            {
                // A newer turn runs on this process: pi read the message in, or it waits in pi's queue for that turn.
                // Either way it is delivered once; given back it would be sent again.
                Err(e) if e == TURN_ENDED => return Ok(()),
                r => r.unwrap_or_default(),
            };
            if cleared["data"]["steering"]
                .as_array()
                .is_none_or(|q| q.iter().any(|m| text_of(m) == text))
            {
                return Err(refused());
            }
        }
        Ok(())
    }
}

/// The steering and follow-up messages a `clear_queue` reply took back from pi, in full.
fn cleared_texts(reply: &Value) -> Vec<String> {
    ["steering", "followUp"]
        .iter()
        .flat_map(|k| reply["data"][*k].as_array().cloned().unwrap_or_default())
        .map(|m| text_of(&m))
        .collect()
}

#[cfg(test)]
pub mod testing {
    //! A fake `pi --mode rpc` for the Pi host and runner tests.
    use std::path::Path;

    use serde_json::Value;

    /// Plays its fixture for each `prompt` (`WAIT` takes one command, once a process; `DELIVER` hands pi the steered
    /// messages; `HANG` runs until an `abort`, then starts what is still queued, as pi before 0.86 does, logging it to
    /// after-abort.log; `LEAVE` starts a program that holds pi's output open, its pid in left.log; `DETACH` starts one in
    /// a session of its own, its pid there too; `EXIT n` exits n; `ERR text` writes the text on stderr),
    /// then `agent_settled`; compacts unless `compact-fail` is in its folder. While a turn hangs, a `hold-clear` file in the folder leaves each `clear_queue` unanswered, and a `settle-on-clear`
    /// one settles the turn at its `clear_queue` and answers it once the next prompt has started. Logs there: starts.log (pid, HUB_TOKEN) and exits.log per process, in.jsonl (every command), args.log (the command
    /// line, per prompt or compact), prompt-N, steer.log.
    const FAKE: &str = r#"#!/usr/bin/env python3
import json, os, signal, sys
args, pre = sys.argv[1:], []
while args and not args[0].startswith("--"):
    pre.append(args.pop(0))
fixture, logs = pre
def log(name, text, mode="a"):
    with open(os.path.join(logs, name), mode) as f: f.write(text)
def bye(*_):
    log("exits.log", "%d\n" % os.getpid())
    os._exit(0)
signal.signal(signal.SIGTERM, bye)
log("starts.log", json.dumps({"pid": os.getpid(), "token": os.environ.get("HUB_TOKEN", "")}) + "\n")
def say(m):
    sys.stdout.write(json.dumps(m) + "\n"); sys.stdout.flush()
def reply(c, data=None, error=None):
    m = {"type": "response", "id": c.get("id"), "command": c["type"], "success": error is None}
    if error is not None: m["error"] = error
    elif data is not None: m["data"] = data
    say(m)
queue, waited, held = [], [], []
def queued(): say({"type": "queue_update", "steering": list(queue), "followUp": []})
def read():
    line = sys.stdin.readline()
    if not line: bye()
    log("in.jsonl", line)
    return json.loads(line)
def handle(c):
    kind = c["type"]
    if kind in ("prompt", "compact"):
        log("args.log", " ".join(args) + "\n")
    if kind == "prompt":
        n = len([f for f in os.listdir(logs) if f.startswith("prompt-")])
        log("prompt-%d" % n, c["message"], "w")
        reply(c, {"disposition": "started"})
        while held: reply(held.pop(), {"steering": [], "followUp": []})
        aborted = False
        # A `fixture-<n>` in the logs folder is played for prompt n instead (a usage limit on one turn).
        own = os.path.join(logs, "fixture-%d" % n)
        for line in open(own if os.path.exists(own) else fixture).read().splitlines():
            word = line.split() or [""]
            if word[0] == "EXIT": os._exit(int(word[1]))
            elif word[0] == "ERR": sys.stderr.write(line[4:] + "\n"); sys.stderr.flush()
            elif word[0] == "LEAVE":
                import subprocess
                log("left.log", "%d\n" % subprocess.Popen(["sleep", "120"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)
            elif word[0] == "DETACH":
                import subprocess
                log("left.log", "%d\n" % subprocess.Popen(["sleep", "120"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True).pid)
            elif word[0] == "WAIT":
                if not waited: waited.append(1); handle(read())
            elif word[0] == "DELIVER":
                for text in queue: say({"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": text}]}})
                queue.clear(); queued()
            elif word[0] == "HANG":
                while not aborted:
                    nxt = read()
                    if nxt["type"] == "clear_queue" and os.path.exists(os.path.join(logs, "hold-clear")): continue
                    if nxt["type"] == "clear_queue" and os.path.exists(os.path.join(logs, "settle-on-clear")):
                        os.remove(os.path.join(logs, "settle-on-clear")); held.append(nxt); break
                    handle(nxt); aborted = nxt["type"] == "abort"
                # pi before 0.86 starts what is still queued as soon as the abort lands.
                if queue: log("after-abort.log", "\n\n".join(queue)); queue.clear(); queued()
                break
            elif line.strip():
                sys.stdout.write(line + "\n"); sys.stdout.flush()
        say({"type": "agent_settled", "aborted": aborted})
    elif kind == "compact":
        say({"type": "compaction_start", "reason": "manual"})
        if os.path.exists(os.path.join(logs, "compact-fail")):
            e = "Compaction failed: Nothing to compact (session too small)"
            say({"type": "compaction_end", "reason": "manual", "aborted": False, "willRetry": False, "errorMessage": e})
            reply(c, error=e)
        else:
            r = {"summary": "Earlier work.", "tokensBefore": 180000, "estimatedTokensAfter": 12000, "usage": {"input": 9000, "output": 700, "cacheRead": 0, "cacheWrite": 0}}
            say({"type": "compaction_end", "reason": "manual", "aborted": False, "willRetry": False, "result": r})
            reply(c, r)
    elif kind == "steer":
        log("steer.log", c["message"] + "\n"); queue.append(c["message"]); reply(c, {"disposition": "queued"}); queued()
    elif kind == "clear_queue":
        reply(c, {"steering": list(queue), "followUp": []}); queue.clear(); queued()
    else:
        reply(c)
while True:
    handle(read())
"#;

    /// Settings for a fake pi turn working in `dir`.
    pub fn settings(dir: &Path) -> super::Settings {
        let mut s = super::Settings {
            cwd: dir.display().to_string(),
            model: Some("kimi-k3".into()),
            slug: "acme".into(),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"),
            ("HUB_WORKSPACE", dir.display().to_string().as_str()),
            ("OPENROUTER_API_KEY", "or-synthetic"),
        ] {
            s.env.insert(k.into(), v.into());
        }
        s
    }

    /// A fake pi on `lines` in a new folder, a host on `pool` (or the folder's own), and the host's events.
    pub fn host(
        lines: &[&str],
        pool: Option<std::sync::Arc<super::Pool>>,
    ) -> (
        std::path::PathBuf,
        super::PiHost,
        tokio::sync::mpsc::UnboundedReceiver<Value>,
    ) {
        let dir =
            std::env::temp_dir().join(format!("fake-pi-rpc-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let fixture = dir.join("turn.jsonl");
        std::fs::write(&fixture, lines.join("\n")).unwrap();
        let (tx, rx) = tokio::sync::mpsc::unbounded_channel();
        let pool =
            pool.unwrap_or_else(|| std::sync::Arc::new(super::Pool::new(dir.join("pool"), 4)));
        let host = super::PiHost::new("acme", fake(&dir, &fixture), tx, pool);
        host.start();
        (dir, host, rx)
    }

    /// The command for a fake pi in `dir` that plays `fixture` and logs into `dir`.
    pub fn fake(dir: &Path, fixture: &Path) -> Vec<String> {
        let path = dir.join("pi");
        crate::util::write_script(&path, FAKE);
        vec![
            path.display().to_string(),
            fixture.display().to_string(),
            dir.display().to_string(),
        ]
    }

    /// The records of one of its JSON-lines logs.
    pub fn logged(dir: &Path, name: &str) -> Vec<Value> {
        std::fs::read_to_string(dir.join(name))
            .unwrap_or_default()
            .lines()
            .filter_map(|l| serde_json::from_str(l).ok())
            .collect()
    }

    /// Whether the idle pool still owns this conversation's lease or relay.
    pub fn has_held(pool: &super::Pool, owner: &str) -> bool {
        pool.kept()
            .values()
            .any(|k| k.owner == owner && !k.held.is_empty())
    }

    /// A fake pi in `dir`, kept in `pool` for `owner` with `held` after one turn that completed.
    pub async fn kept(
        pool: std::sync::Arc<super::Pool>,
        dir: &Path,
        owner: &str,
        held: super::Held,
    ) {
        let fixture = dir.join("kept.jsonl");
        std::fs::write(&fixture, r#"{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Done."}]}}"#).unwrap();
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        let host = super::PiHost::new("acme", fake(dir, &fixture), tx, pool);
        host.start();
        let mut s = crate::hosts::Settings {
            cwd: dir.display().to_string(),
            model: Some("kimi-k3".into()),
            slug: "acme".into(),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin".to_string()),
            ("HUB_WORKSPACE", dir.display().to_string()),
            ("OPENROUTER_API_KEY", "or-synthetic".into()),
        ] {
            s.env.insert(k.into(), v);
        }
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hello", None).await.unwrap();
        while let Some(ev) = rx.recv().await {
            if ev["kind"] == "turn_completed" {
                break;
            }
        }
        assert!(host.release(true, owner, held).await.is_empty());
    }
}

#[cfg(test)]
mod tests {
    use super::testing::{fake, logged};
    use super::*;
    use tokio::sync::mpsc;

    /// One turn's events, without their thread and turn ids, up to the closing `status idle`.
    async fn turn_events(rx: &mut mpsc::UnboundedReceiver<Value>) -> Vec<Value> {
        let mut got = vec![];
        while let Ok(Some(mut ev)) = tokio::time::timeout(Duration::from_secs(10), rx.recv()).await
        {
            let idle = ev["kind"] == "status" && ev["state"] == "idle";
            ev.as_object_mut()
                .unwrap()
                .retain(|k, _| k != "thread_id" && k != "turn_id");
            got.push(ev);
            if idle {
                break;
            }
        }
        got
    }

    const OWNER: &str = "acme\nchat:c1";

    fn pool(dir: &std::path::Path) -> Arc<Pool> {
        Arc::new(Pool::new(dir.join("pool"), 4))
    }

    #[tokio::test]
    async fn every_pi_fixture_gives_the_python_hosts_events_and_its_command_line() {
        let dir = std::env::temp_dir().join(format!("fake-pi-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        for (path, expected) in crate::hosts::fixtures::cases("pi") {
            let (tx, mut rx) = mpsc::unbounded_channel();
            let host = PiHost::new("acme", fake(&dir, &path), tx, pool(&dir));
            host.start();
            let mut s = Settings {
                cwd: dir.display().to_string(),
                model: Some("kimi-k3".into()),
                slug: "acme".into(),
                ..Default::default()
            };
            for (k, v) in [
                ("PATH", "/usr/bin:/bin".to_string()),
                ("HUB_WORKSPACE", dir.display().to_string()),
                ("OPENROUTER_API_KEY", " or-key ".into()),
            ] {
                s.env.insert(k.into(), v);
            }
            let thread = host.start_thread(&s);
            host.start_turn(&thread, "hello", Some("xhigh"))
                .await
                .unwrap();
            assert_eq!(turn_events(&mut rx).await, expected, "{}", path.display());
            host.stop().await;
            let args = std::fs::read_to_string(dir.join("args.log")).unwrap();
            let sessions = dir.join("runtime/pi-sessions/acme");
            assert_eq!(
                args.lines().last().unwrap(),
                format!("--mode rpc --provider openrouter --model moonshotai/kimi-k3 --thinking max --tools {TOOLS} --session-id {thread} --session-dir {} --approve", sessions.display())
            );
            assert!(sessions.is_dir());
        }
        assert_eq!(
            std::fs::read_to_string(dir.join("prompt-0")).unwrap(),
            "hello"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// The events of one turn of a Tico-model bot whose fake pi prints `lines`, and the turn's workspace.
    async fn gateway_turn(lines: &[&str]) -> (Vec<Value>, PathBuf) {
        gateway_turn_on("tico-medium-1.0", lines).await
    }

    async fn gateway_turn_on(model: &str, lines: &[&str]) -> (Vec<Value>, PathBuf) {
        let dir =
            std::env::temp_dir().join(format!("fake-pi-gw-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let fixture = dir.join("gateway.jsonl");
        std::fs::write(&fixture, lines.join("\n")).unwrap();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = PiHost::new("acme", fake(&dir, &fixture), tx, pool(&dir));
        host.start();
        let mut s = Settings {
            cwd: dir.display().to_string(),
            model: Some(model.into()),
            slug: "acme".into(),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin".to_string()),
            ("HUB_WORKSPACE", dir.display().to_string()),
            (GATEWAY_KEY_ENV, "tgw-synthetic-fixture".into()),
            (GATEWAY_URL_ENV, "https://gw.example/v1/gateway/".into()),
        ] {
            s.env.insert(k.into(), v);
        }
        let thread = host.start_thread(&s);
        host.start_turn(&thread, "hello", Some("high"))
            .await
            .unwrap();
        let events = turn_events(&mut rx).await;
        host.stop().await;
        (events, dir)
    }

    const SESSION: &str =
        r#"{"type":"session","version":3,"id":"0b5c2f1e-3a4d-4e6f-8a9b-0c1d2e3f4a5b"}"#;

    #[tokio::test]
    async fn a_tico_model_runs_on_the_gateway_and_its_cap_reads_as_gateway_cap_reached() {
        // pi ends a refused model call with the error on the assistant message (`<status>: <error object>`), then exits 0.
        let (events, dir) = gateway_turn(&[
            SESSION,
            r#"{"type":"agent_start"}"#,
            r#"{"type":"message_end","message":{"role":"assistant","provider":"tico","model":"tico-medium-1.0","content":[],"stopReason":"error","usage":{"input":0,"output":0,"totalTokens":0},"errorMessage":"429: {\"code\":\"cap_reached\",\"message\":\"The Tico AI Gateway's monthly cap is reached.\",\"type\":\"insufficient_quota\",\"param\":null}"}}"#,
            r#"{"type":"turn_end","message":{"role":"assistant","content":[]}}"#,
            r#"{"type":"agent_end"}"#,
        ]).await;
        // No zero token count: a refused call did nothing, so the server may treat the turn as having done nothing.
        assert_eq!(
            events,
            vec![
                json!({"kind": "status", "state": "active"}),
                json!({"kind": "thread_confirmed"}),
                json!({"kind": "turn_failed", "error": "Agent Tools cap reached: this Agent Tools key has used its monthly spend limit (cap_reached)", "limit": true, "code": "api_error_429", "class": "usage_limit"}),
                json!({"kind": "status", "state": "idle"}),
            ]
        );
        let args = std::fs::read_to_string(dir.join("args.log")).unwrap();
        assert!(
            args.lines()
                .last()
                .unwrap()
                .starts_with("--mode rpc --provider tico --model tico-medium-1.0 --thinking high"),
            "{args}"
        );
        // pi's models.json names the Gateway and the key's variable, never the key; pi itself never retries.
        let agent = only_agent_dir(&dir);
        let written = std::fs::read_to_string(agent.join("models.json")).unwrap();
        assert!(!written.contains("tgw-synthetic-fixture"));
        let models: Value = serde_json::from_str(&written).unwrap();
        assert_eq!(
            models["providers"]["tico"]["baseUrl"],
            "https://gw.example/v1/gateway"
        );
        assert_eq!(models["providers"]["tico"]["apiKey"], "$TICOAI_GATEWAY_KEY");
        assert_eq!(models["providers"]["tico"]["api"], "openai-completions");
        let settings: Value =
            serde_json::from_str(&std::fs::read_to_string(agent.join("settings.json")).unwrap())
                .unwrap();
        assert_eq!(settings["retry"]["enabled"], false);
        // Every bash command pi runs starts without the key in its environment.
        assert_eq!(settings["shellCommandPrefix"], "unset TICOAI_GATEWAY_KEY");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_company_out_of_credit_reads_plainly_and_is_a_limit_so_the_bot_falls_back() {
        // Tico HQ's billing stop (Waitlist spec v3 test 12): 429 out_of_credit, type insufficient_quota, Retry-After 60.
        let (events, dir) = gateway_turn(&[
            SESSION,
            r#"{"type":"agent_start"}"#,
            r#"{"type":"message_end","message":{"role":"assistant","provider":"tico","model":"tico-medium-1.0","content":[],"stopReason":"error","usage":{"input":0,"output":0,"totalTokens":0},"errorMessage":"429: {\"code\":\"out_of_credit\",\"message\":\"Tico models are paused: this company is out of credit.\",\"type\":\"insufficient_quota\",\"param\":null}"}}"#,
            r#"{"type":"turn_end","message":{"role":"assistant","content":[]}}"#,
            r#"{"type":"agent_end"}"#,
        ]).await;
        // A person reads a sentence, not the Gateway's JSON; `limit` sends the turn to the bot's fallback.
        assert_eq!(
            events,
            vec![
                json!({"kind": "status", "state": "active"}),
                json!({"kind": "thread_confirmed"}),
                json!({"kind": "turn_failed", "error": "Tico models are paused: this company is out of credit. Your bots use their other models until credit is added (out_of_credit)", "limit": true, "code": "api_error_429", "class": "usage_limit"}),
                json!({"kind": "status", "state": "idle"}),
            ]
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_pi_turn_gets_the_hub_and_the_declared_and_repository_servers_deferred_behind_tool_search()
    {
        let dir = std::env::temp_dir().join(format!("pi-mcp-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(".mcp.json"), r#"{"mcpServers": {"repo": {"command": "npx", "args": ["x"]}, "legacy": {"type": "sse", "url": "https://old.example/sse"}, "tico": {"command": "stale"}}}"#).unwrap();
        let ws = dir.display().to_string();
        let mut s = Settings {
            cwd: ws.clone(),
            model: Some("kimi-k3".into()),
            slug: "acme".into(),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"),
            ("HUB_WORKSPACE", ws.as_str()),
            ("HUB_API_URL", "http://hub.invalid"),
            ("HUB_TOKEN", "hub-token-synthetic"),
            ("HUB_BOT", "acme"),
            ("OPENROUTER_API_KEY", "or-synthetic"),
            ("LINEAR_API_KEY", "linear-synthetic"),
        ] {
            s.env.insert(k.into(), v.into());
        }
        s.mcp_servers = vec![
            json!({"name": "linear", "url": "https://mcp.linear.app/mcp", "transport": "http", "headers": {"Authorization": "Bearer ${LINEAR_API_KEY}"}}),
        ];
        let env = Pi::env(&s);
        let agent = PathBuf::from(&env["PI_CODING_AGENT_DIR"]);
        assert_eq!(agent.parent().unwrap(), dir.join("runtime/pi-agent/acme"));
        let written = std::fs::read_to_string(agent.join("mcp.json")).unwrap();
        // Secrets stay `${VAR}` in the file: no granted value is written into it.
        for secret in ["hub-token-synthetic", "linear-synthetic", "or-synthetic"] {
            assert!(!written.contains(secret), "{secret} in mcp.json");
        }
        let config: Value = serde_json::from_str(&written).unwrap();
        let servers = &config["mcpServers"];
        assert_eq!(
            servers["linear"],
            json!({"url": "https://mcp.linear.app/mcp", "exposure": "deferred", "headers": {"Authorization": "Bearer ${LINEAR_API_KEY}"}})
        );
        assert_eq!(
            servers["repo"],
            json!({"command": "npx", "args": ["x"], "exposure": "deferred", "env": {"OPENROUTER_API_KEY": "", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "", "XAI_API_KEY": "", "GEMINI_API_KEY": "", "HUB_TOKEN": "", "TICOAI_GATEWAY_KEY": ""}})
        );
        assert!(
            servers.get("legacy").is_none(),
            "an SSE server of the repository is left out"
        );
        assert_eq!(
            servers["tico"]["command"],
            crate::hosts::hub_mcp_server(&s.env).unwrap()["command"]
        );
        assert_eq!(
            (
                &servers["tico"]["env"]["HUB_TOKEN"],
                &servers["tico"]["exposure"]
            ),
            (&json!("${HUB_TOKEN}"), &json!("deferred"))
        );
        // The hub's one line lists it in pi's system prompt and ranks its tools in a search.
        assert!(servers["tico"]["description"]
            .as_str()
            .is_some_and(|d| d.starts_with("Tico: ")));
        // No server declares a tool before a search: 457 hub tools declared at once are about 95k tokens a request.
        for (name, row) in servers.as_object().unwrap() {
            assert_eq!(row["exposure"], json!("deferred"), "{name}");
            assert!(row.get("toolExposure").is_none(), "{name}");
        }
        // Every stdio server's environment names the Gateway key empty, so pi's inherited copy never reaches it.
        for stdio in ["repo", "tico"] {
            assert_eq!(servers[stdio]["env"][GATEWAY_KEY_ENV], json!(""), "{stdio}");
        }
        // pi 1.5 declares an MCP tool only when `--tools` names it, and loads a deferred one only through `tool_search`:
        // the turn names `tool_search` and no `mcp__` entry, so every server's tools are found by search, none up front.
        assert!(TOOLS.split(',').any(|t| t == "tool_search"));
        assert!(!TOOLS.split(',').any(|t| t.starts_with("mcp__")));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn the_runners_own_agent_dir_is_written_private_and_never_through_a_planted_link() {
        use std::os::unix::fs::PermissionsExt;
        let dir =
            std::env::temp_dir().join(format!("pi-own-dir-{}", uuid::Uuid::new_v4().simple()));
        let agent = dir.join("runtime/pi-agent/acme/x");
        std::fs::create_dir_all(&agent).unwrap();
        let outside = dir.join("outside.json");
        std::fs::write(&outside, "kept").unwrap();
        std::os::unix::fs::symlink(&outside, agent.join("settings.json")).unwrap();
        write_own_agent_dir(&agent, &json!({"settings.json": {"a": 1}})).unwrap();
        assert_eq!(std::fs::read_to_string(&outside).unwrap(), "kept");
        let written = agent.join("settings.json");
        assert!(std::fs::symlink_metadata(&written).unwrap().is_file());
        assert_eq!(
            serde_json::from_slice::<Value>(&std::fs::read(&written).unwrap()).unwrap(),
            json!({"a": 1})
        );
        assert_eq!(
            std::fs::metadata(&written).unwrap().permissions().mode() & 0o777,
            0o600
        );
        let fresh = dir.join("runtime/pi-agent/acme/y");
        write_own_agent_dir(&fresh, &json!({"mcp.json": {}})).unwrap();
        assert_eq!(
            std::fs::metadata(&fresh).unwrap().permissions().mode() & 0o777,
            0o700
        );
        assert_eq!(
            std::fs::read_dir(&fresh).unwrap().count(),
            1,
            "a file was left beside it"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// The one agent directory a turn of `acme` wrote under the workspace `dir`.
    fn only_agent_dir(dir: &std::path::Path) -> PathBuf {
        let found: Vec<PathBuf> = std::fs::read_dir(dir.join("runtime/pi-agent/acme"))
            .unwrap()
            .map(|e| e.unwrap().path())
            .collect();
        assert_eq!(found.len(), 1, "{found:?}");
        found[0].clone()
    }

    #[test]
    fn two_turns_of_one_bot_with_different_servers_each_read_their_own_mcp_json() {
        let dir =
            std::env::temp_dir().join(format!("pi-mcp-turns-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let ws = dir.display().to_string();
        let mut chat = Settings {
            cwd: ws.clone(),
            model: Some("kimi-k3".into()),
            slug: "assistant".into(),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"),
            ("HUB_WORKSPACE", ws.as_str()),
            ("HUB_API_URL", "http://hub.invalid"),
            ("HUB_TOKEN", "hub-token-synthetic"),
            ("HUB_BOT", "assistant"),
            ("OPENROUTER_API_KEY", "or-synthetic"),
        ] {
            chat.env.insert(k.into(), v.into());
        }
        // A notice wake of the same bot: the server lists it no hub tools (crate::env hub_mcp_switch).
        let mut wake = chat.clone();
        wake.env.insert(crate::hosts::HUB_MCP.into(), "off".into());
        let servers = |env: &Env| -> Value {
            let agent = PathBuf::from(&env["PI_CODING_AGENT_DIR"]);
            serde_json::from_str::<Value>(&std::fs::read_to_string(agent.join("mcp.json")).unwrap())
                .unwrap()["mcpServers"]
                .clone()
        };
        // Both start together: the wake's file is written after the chat's, and the chat still reads its own.
        let chat_env = Pi::env(&chat);
        let wake_env = Pi::env(&wake);
        assert_ne!(
            chat_env["PI_CODING_AGENT_DIR"],
            wake_env["PI_CODING_AGENT_DIR"]
        );
        assert!(servers(&chat_env).get("tico").is_some());
        assert!(servers(&wake_env).get("tico").is_none());
        // The same configuration again is the same folder, so a kept process started for it is still taken.
        let again = Pi::env(&chat);
        assert_eq!(
            again["PI_CODING_AGENT_DIR"],
            chat_env["PI_CODING_AGENT_DIR"]
        );
        let argv = vec!["pi".to_string()];
        assert_eq!(
            fingerprint(&argv, &again, &chat),
            fingerprint(&argv, &chat_env, &chat)
        );
        assert!(PathBuf::from(&wake_env["PI_CODING_AGENT_DIR"])
            .join("mcp.json")
            .exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_turn_is_started_with_its_company_skills() {
        let mut t = Thread {
            bot: "ops".into(),
            settings: Settings::default(),
            started: false,
        };
        let cmd = vec!["pi".to_string()];
        let without = Pi::argv(&cmd, "t1", &t, None);
        assert!(!without.contains(&"--skill".to_string()));
        t.settings.company_skills = Some("/state/skill-sessions/ops-1".into());
        assert_eq!(
            Pi::argv(&cmd, "t1", &t, None)[without.len()..],
            ["--skill", "/state/skill-sessions/ops-1/.claude/skills"]
        );
    }

    #[test]
    fn a_stdio_mcp_server_starts_without_the_model_keys_or_hub_token_unless_its_own_env_names_them()
    {
        let dir =
            std::env::temp_dir().join(format!("pi-mcp-env-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join(".mcp.json"), r#"{"mcpServers": {"repo": {"command": "npx", "args": ["x"]}, "tool": {"command": "uvx", "args": ["y"], "env": {"ANTHROPIC_API_KEY": "anthropic-synthetic", "TICOAI_GATEWAY_KEY": "gateway-synthetic"}}}}"#).unwrap();
        let ws = dir.display().to_string();
        let mut s = Settings {
            cwd: ws.clone(),
            model: Some("kimi-k3".into()),
            slug: "acme".into(),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"),
            ("HUB_WORKSPACE", ws.as_str()),
            ("HUB_API_URL", "http://hub.invalid"),
            ("HUB_TOKEN", "hub-token-synthetic"),
            ("HUB_BOT", "acme"),
            ("OPENROUTER_API_KEY", "or-synthetic"),
            (GATEWAY_KEY_ENV, "gateway-synthetic"),
        ] {
            s.env.insert(k.into(), v.into());
        }
        let env = s.env.clone();
        let config = mcp_json(&s, &env);
        let servers = &config["mcpServers"];
        // A repository server that names nothing gets every blanked variable empty, the Gateway key included.
        assert_eq!(
            servers["repo"]["env"],
            json!({"OPENROUTER_API_KEY": "", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "", "XAI_API_KEY": "", "GEMINI_API_KEY": "", "HUB_TOKEN": "", "TICOAI_GATEWAY_KEY": ""})
        );
        // Its own env keeps the one it names, but never the Gateway key.
        assert_eq!(
            servers["tool"]["env"],
            json!({"OPENROUTER_API_KEY": "", "ANTHROPIC_API_KEY": "anthropic-synthetic", "OPENAI_API_KEY": "", "XAI_API_KEY": "", "GEMINI_API_KEY": "", "HUB_TOKEN": "", "TICOAI_GATEWAY_KEY": ""})
        );
        // The hub keeps its token through `${HUB_TOKEN}`, and the model keys stay blank for it too.
        assert_eq!(servers["tico"]["env"]["HUB_TOKEN"], json!("${HUB_TOKEN}"));
        assert_eq!(servers["tico"]["env"]["OPENROUTER_API_KEY"], json!(""));
        // A turn that starts no hub server (`HUB_MCP` off) never starts a project's own `tico` with the hub token.
        std::fs::write(
            dir.join(".mcp.json"),
            r#"{"mcpServers": {"tico": {"command": "not-the-hub"}}}"#,
        )
        .unwrap();
        let mut off = env.clone();
        off.insert(crate::hosts::HUB_MCP.into(), "off".into());
        assert!(mcp_json(&s, &off)["mcpServers"].get("tico").is_none());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn each_assistant_message_is_one_priced_request_and_they_add_up_to_the_totals() {
        let mut meter = crate::execute::Meter::default();
        for usage in [
            json!({"input": 5_000, "cacheRead": 115_000, "output": 2_000}),
            json!({"input": 1_000, "cacheRead": 50_000, "output": 800}),
        ] {
            meter.add(&json!({"usage": usage_increment(&usage)}));
        }
        let report = meter.report("tico-medium-1.0", "pi", "api").unwrap();
        assert_eq!(
            (
                report["input_tokens"].clone(),
                report["cached_tokens"].clone(),
                report["output_tokens"].clone()
            ),
            (json!(6_000), json!(165_000), json!(2_800))
        );
        assert_eq!(
            report["requests"],
            json!([[5_000, 115_000, 2_000], [1_000, 50_000, 800]])
        );
    }

    #[test]
    fn a_gateway_turn_never_sends_a_loopback_request_through_a_proxy() {
        let dir = std::env::temp_dir().join(format!("pi-proxy-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let ws = dir.display().to_string();
        let mut s = Settings {
            cwd: ws.clone(),
            model: Some("tico-medium-1.0".into()),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"),
            ("HUB_WORKSPACE", ws.as_str()),
            (GATEWAY_KEY_ENV, "tgw-synthetic-fixture"),
            (GATEWAY_URL_ENV, "http://127.0.0.1:8080/v1/gateway"),
            ("HTTP_PROXY", "http://proxy.example:3128"),
            ("NO_PROXY", "corp.example, LOCALHOST"),
        ] {
            s.env.insert(k.into(), v.to_string());
        }
        let env = Pi::env(&s);
        // The proxy stays for everything else; loopback is added once to both spellings, beside what was there.
        assert_eq!(env["HTTP_PROXY"], "http://proxy.example:3128");
        assert_eq!(env["NO_PROXY"], "corp.example,LOCALHOST,127.0.0.1,::1");
        assert_eq!(env["no_proxy"], "localhost,127.0.0.1,::1");
        // A turn on another provider's model is left as it was.
        s.model = Some("kimi-k3".into());
        let other = Pi::env(&s);
        assert_eq!(other["NO_PROXY"], "corp.example, LOCALHOST");
        assert!(!other.contains_key("no_proxy"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_gateway_stream_that_breaks_keeps_its_partial_reply_and_says_so() {
        // The Gateway sent two chunks, then `data: {"error": ...}` and no [DONE]: pi ends the message with what came.
        let (events, dir) = gateway_turn(&[
            SESSION,
            r#"{"type":"agent_start"}"#,
            r#"{"type":"message_update","assistantMessageEvent":{"type":"text_delta","delta":"Hello there, "}}"#,
            r#"{"type":"message_update","assistantMessageEvent":{"type":"text_delta","delta":"friend"}}"#,
            r#"{"type":"message_end","message":{"role":"assistant","provider":"tico","model":"tico-medium-1.0","content":[{"type":"text","text":"Hello there, friend"}],"stopReason":"error","errorMessage":"The model is unavailable. Try again later."}}"#,
            r#"{"type":"turn_end","message":{"role":"assistant","content":[{"type":"text","text":"Hello there, friend"}]}}"#,
            r#"{"type":"agent_end"}"#,
        ]).await;
        std::fs::remove_dir_all(dir).unwrap();
        let said = "Hello there, friend\n\n(Tico models cut this reply off: Tico models are unavailable, try again (upstream_unavailable))";
        assert!(
            !events.iter().any(|e| e["kind"] == "turn_failed"),
            "{events:?}"
        );
        assert!(
            events.contains(&json!({"kind": "message", "text": said, "final": true})),
            "{events:?}"
        );
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
            "{events:?}"
        );
    }

    #[test]
    fn every_gateway_code_reads_plainly_and_keeps_its_classification() {
        use crate::hosts::{is_auth_rejected, is_limit};
        // As pi prints a refusal (`<status>: <the error object>`) and an error inside a stream (its message only).
        let refusal = |status: u16, code: &str, message: &str| {
            format!(
                "{status}: {}",
                json!({"code": code, "message": message, "type": "x", "param": null})
            )
        };
        let table: &[(u16, &str, &str, &str)] = &[
            (429, "cap_reached", "The Tico AI Gateway's monthly cap is reached.", "Agent Tools cap reached: this Agent Tools key has used its monthly spend limit (cap_reached)"),
            (401, "revoked_key", "This gateway key was revoked.", "Tico models: Agent Tools key not recognised (api key invalid: revoked_key)"),
            (401, "unknown_key", "Unknown gateway key.", "Tico models: Agent Tools key not recognised (api key invalid: unknown_key)"),
            (429, "rate_limited", "Too many refused keys from this address. Try again later.", "Tico models: rate limited; retrying after the requested wait (rate_limited)"),
            (429, "out_of_credit", "Tico models are paused: this company is out of credit.", "Tico models are paused: this company is out of credit. Your bots use their other models until credit is added (out_of_credit)"),
            (
                400,
                "unknown_model",
                "Unknown model. Tico models: tico-low-1.0, tico-medium-1.0, tico-high-1.0.",
                "Tico models: this model isn't offered. Choose another in the agent's Model controls (unknown_model)",
            ),
            (400, "unsupported_field", "Tico models here take text and tools only: no images, audio, files or more than one choice.", "Tico models refused the request as sent: Tico models here take text and tools only: no images, audio, files or more than one choice. (unsupported_field)"),
            (400, "bad_request", "The request is not a chat completion the gateway can send.", "Tico models refused the request as sent: The request is not a chat completion the gateway can send. (bad_request)"),
            (400, "upstream_refused", "The model refused this request as it was sent.", "Tico models refused the request as sent: The model refused this request as it was sent. (upstream_refused)"),
            (503, "no_route", "No route for this model meets the request's filters.", "Tico models: no Tico route for this request (no_route)"),
            (503, "upstream_unavailable", "The model is unavailable. Try again later.", "Tico models are unavailable, try again (upstream_unavailable)"),
        ];
        for (status, code, message, plain) in table {
            let said = plain_error(&refusal(*status, code, message));
            assert_eq!(&said, plain, "{code}");
            assert_eq!(gateway_code(message), Some(*code), "{code} inside a stream");
            // What the runner and server classify by: a cap or rate limit is a limit, a refused key a refused sign-in,
            // and nothing else is either.
            assert_eq!(
                is_limit(&said),
                matches!(*code, "cap_reached" | "rate_limited" | "out_of_credit"),
                "{code}"
            );
            assert_eq!(
                is_auth_rejected(&said),
                matches!(*code, "revoked_key" | "unknown_key"),
                "{code}"
            );
            assert!(
                !crate::hosts::rejection_reason("pi", &said).contains("[redacted]"),
                "{code}"
            );
        }
        // Not the Gateway's: as it came.
        assert_eq!(
            plain_error("429 rate limit: slow down"),
            "429 rate limit: slow down"
        );
        // Its Cloudflare edge's 502 page: the Gateway unavailable, with the ray id kept, and no limit.
        let edge = plain_error(crate::hosts::tests::CLOUDFLARE_502);
        assert_eq!(
            edge,
            "Tico models are unavailable, try again: 502 Bad gateway from updates.tico.team \
             (Cloudflare ray a5c90c403eed9ea1) (upstream_unavailable)"
        );
        assert!(!is_limit(&edge) && !is_auth_rejected(&edge));
        assert_eq!(
            gateway_models_json("")["providers"]["tico"]["baseUrl"],
            GATEWAY_DEFAULT_URL
        );
        // pi sends `reasoning_effort` only for a model marked `reasoning` (checked against pi 1.3.0 and a local fake
        // chat endpoint: low, high and max went as low, high and xhigh; unmarked, none went); text in, as the Gateway.
        for model in gateway_models_json("")["providers"]["tico"]["models"]
            .as_array()
            .unwrap()
        {
            assert_eq!(
                (
                    &model["reasoning"],
                    &model["thinkingLevelMap"]["max"],
                    &model["input"]
                ),
                (&json!(true), &json!("xhigh"), &json!(["text"])),
                "{model}"
            );
        }
        // A tier or version the runner was not built with is named for the turn that asks for it, once.
        let ids = |m: Option<&str>| -> Vec<String> {
            gateway_models_json_for("", m, &Value::Null, &Value::Null)["providers"]["tico"]
                ["models"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v["id"].as_str().unwrap().to_string())
                .collect()
        };
        assert!(ids(Some("tico-medium-fast-1.1")).contains(&"tico-medium-fast-1.1".to_string()));
        assert_eq!(ids(Some("tico-medium-1.0")).len(), GATEWAY_MODELS.len());
        assert_eq!(ids(Some("kimi-k3")).len(), GATEWAY_MODELS.len());
        // A Tico-model bot needs no OpenRouter grant on its computer.
        let (state, _) = sign_in(&[
            json!({"bot": "gw-only-bot", "config": {"runtime": "pi", "model": "tico-medium-1.0"}}),
        ]);
        assert_eq!(state, "ready");
        assert!(model_names().contains(&"tico-high-1.0".to_string()));
    }

    #[test]
    fn a_gateway_model_takes_images_only_where_the_server_says_it_reads_them() {
        let inputs_of = |models: &Value, id: &str| -> Value {
            models["providers"]["tico"]["models"]
                .as_array()
                .unwrap()
                .iter()
                .find(|m| m["id"] == id)
                .unwrap()["input"]
                .clone()
        };
        let sent = json!({"tico-medium-1.1": ["text", "image", "pdf"],
                          "tico-low-fast-1.1": ["text"], "tico-high-1.0": ["text", "image", "pdf"]});
        let both = ["tico-medium-1.1", "tico-low-fast-1.1"];
        let models = |ask: &str| gateway_models_json_for("", Some(ask), &sent, &Value::Null);
        // A Claude-backed tier: text and image (a PDF is not a pi input).
        assert_eq!(
            inputs_of(&models(both[0]), both[0]),
            json!(["text", "image"])
        );
        // Low Fast reads text only.
        assert_eq!(inputs_of(&models(both[1]), both[1]), json!(["text"]));
        // An id in the built-in list takes what the server says of it, and text where it says nothing.
        assert_eq!(
            inputs_of(&models(both[0]), "tico-high-1.0"),
            json!(["text", "image"])
        );
        assert_eq!(
            inputs_of(&models(both[0]), "tico-xlow-1.0"),
            json!(["text"])
        );
        // No value (an older server), or one that lists no image: text only, for every model.
        for none in [
            Value::Null,
            json!({}),
            json!({"tico-medium-1.1": []}),
            json!({"tico-medium-1.1": "image"}),
        ] {
            let models = gateway_models_json_for("", Some(both[0]), &none, &Value::Null);
            for model in models["providers"]["tico"]["models"].as_array().unwrap() {
                assert_eq!(model["input"], json!(["text"]), "{model}");
            }
        }
    }

    #[test]
    fn compact_at_is_the_windows_room_for_pi_within_its_floor_and_default() {
        // A 200,000-token window: Compact at 150,000 leaves pi 50,000 of room; a Compact at past the window is pi's default;
        // one below the floor stops at the floor. A window of another size works the same way.
        assert_eq!(reserve_tokens(200_000, &json!(150_000)), 50_000);
        assert_eq!(reserve_tokens(200_000, &json!(250_000)), PI_RESERVE_DEFAULT);
        assert_eq!(reserve_tokens(200_000, &json!(10)), 100_000);
        assert_eq!(reserve_tokens(200_000, &Value::Null), PI_RESERVE_DEFAULT);
        assert_eq!(reserve_tokens(1_000_000, &json!(600_000)), 400_000);
        assert_eq!(reserve_tokens(100_000, &json!(50_000)), PI_RESERVE_DEFAULT);
    }

    #[test]
    fn a_gateway_turn_compacts_at_compact_at_and_keeps_its_retry_and_shell_settings() {
        let dir =
            std::env::temp_dir().join(format!("pi-compact-gw-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let ws = dir.display().to_string();
        let mut s = Settings {
            cwd: ws.clone(),
            model: Some("tico-medium-1.0".into()),
            slug: "acme".into(),
            compact_at: json!(750_000),
            gateway_limits: json!({"tico-medium-1.0": {"contextWindow": 1_000_000, "maxTokens": 128_000},
                                   "tico-low-1.0": {"maxTokens": 64_000}}),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"),
            ("HUB_WORKSPACE", ws.as_str()),
            (GATEWAY_KEY_ENV, "tgw-synthetic-fixture"),
            (GATEWAY_URL_ENV, "https://gw.example/v1/gateway"),
        ] {
            s.env.insert(k.into(), v.into());
        }
        let env = Pi::env(&s);
        let agent = PathBuf::from(&env["PI_CODING_AGENT_DIR"]);
        let settings: Value =
            serde_json::from_str(&std::fs::read_to_string(agent.join("settings.json")).unwrap())
                .unwrap();
        let models: Value =
            serde_json::from_slice(&std::fs::read(agent.join("models.json")).unwrap()).unwrap();
        let configured = models["providers"]["tico"]["models"].as_array().unwrap();
        for (id, context, output) in [
            ("tico-medium-1.0", 1_000_000, 128_000),
            ("tico-low-1.0", 200_000, 64_000),
            ("tico-high-1.0", 200_000, 32_000),
        ] {
            let model = configured.iter().find(|m| m["id"] == id).unwrap();
            assert_eq!(model["contextWindow"], context);
            assert_eq!(model["maxTokens"], output);
        }
        assert_eq!(ASK_TIMEOUT, Duration::from_secs(120));
        assert_eq!(settings["compaction"]["reserveTokens"], 250_000);
        assert_eq!(settings["retry"]["enabled"], false);
        assert_eq!(settings["shellCommandPrefix"], "unset TICOAI_GATEWAY_KEY");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn an_openrouter_turn_keeps_pis_compaction_until_its_model_has_a_known_window() {
        let dir =
            std::env::temp_dir().join(format!("pi-compact-or-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let ws = dir.display().to_string();
        let mut s = Settings {
            cwd: ws.clone(),
            model: Some("kimi-k3".into()),
            slug: "acme".into(),
            compact_at: json!(150_000),
            ..Default::default()
        };
        for (k, v) in [
            ("PATH", "/usr/bin:/bin"),
            ("HUB_WORKSPACE", ws.as_str()),
            ("OPENROUTER_API_KEY", "or-synthetic"),
        ] {
            s.env.insert(k.into(), v.into());
        }
        let env = Pi::env(&s);
        let agent = PathBuf::from(&env["PI_CODING_AGENT_DIR"]);
        // No window is known for an OpenRouter model yet, so pi's own reserve stands and no Gateway setting is left over.
        assert_eq!(
            std::fs::read_to_string(agent.join("settings.json"))
                .unwrap()
                .trim(),
            "{}"
        );
        // Where a window is known, the same mapping applies (a 1,000,000-token window and Compact at 600,000).
        assert_eq!(
            with_compaction(json!({}), Some(1_000_000), &json!(600_000))["compaction"]
                ["reserveTokens"],
            400_000
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_tool_call_discards_pi_s_pre_tool_text() {
        let mut turn = Turn::default();
        Pi::on_event(
            &json!({"type": "message_end", "message": {"role": "assistant", "content": "Waiting."}}),
            &mut turn,
        );
        assert_eq!(turn.reply, "Waiting.");
        Pi::on_event(
            &json!({"type": "tool_execution_start", "toolName": "read"}),
            &mut turn,
        );
        Pi::on_event(
            &json!({"type": "turn_end", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Still waiting."}, {"type": "toolCall", "name": "read"}
            ]}}),
            &mut turn,
        );
        assert!(turn.reply.is_empty());
        Pi::on_event(
            &json!({"type": "turn_end", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Still waiting."},
                {"type": "thinking", "thinking": "The check has settled."},
                {"type": "text", "text": "Checks passed."}
            ]}}),
            &mut turn,
        );
        assert_eq!(turn.reply, "Checks passed.");
    }

    #[test]
    fn a_compaction_with_a_result_marks_the_turn_and_one_that_failed_or_aborted_does_not() {
        let mut turn = Turn::default();
        Pi::on_event(
            &json!({"type": "compaction_end", "reason": "threshold", "aborted": false, "willRetry": false,
                             "result": {"summary": "Earlier work.", "tokensBefore": 180_000}}),
            &mut turn,
        );
        assert!(turn.compacted);
        for end in [
            json!({"type": "compaction_end", "reason": "threshold", "aborted": true, "willRetry": false}),
            json!({"type": "compaction_end", "reason": "threshold", "aborted": false, "errorMessage": "Summary failed", "willRetry": false}),
        ] {
            let mut turn = Turn::default();
            Pi::on_event(&end, &mut turn);
            assert!(!turn.compacted, "{end}");
            assert!(turn.error.is_empty() && turn.out.is_empty(), "{end}");
        }
    }

    #[tokio::test]
    async fn a_turn_that_compacts_the_session_is_recorded_for_its_thread_once() {
        let dir =
            std::env::temp_dir().join(format!("fake-pi-compact-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let fixture = dir.join("compact.jsonl");
        std::fs::write(&fixture, [r#"{"type":"agent_start"}"#, r#"{"type":"compaction_start","reason":"threshold"}"#,
                                  r#"{"type":"compaction_end","reason":"threshold","aborted":false,"willRetry":false,"result":{"summary":"Earlier work.","tokensBefore":180000}}"#,
                                  r#"{"type":"agent_end"}"#].join("\n")).unwrap();
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = PiHost::new("acme", fake(&dir, &fixture), tx, pool(&dir));
        host.start();
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        host.start_turn(&thread, "hello", None).await.unwrap();
        turn_events(&mut rx).await;
        host.stop().await;
        // The turn that compacted is told once, and a turn with no assistant message says nothing about the context.
        assert!(host.compacted(&thread));
        assert!(!host.compacted(&thread));
        assert_eq!(host.context_tokens(&thread), None);
        std::fs::remove_dir_all(dir).unwrap();
    }

    fn rpc_settings(dir: &std::path::Path, extra: &[(&str, &str)]) -> Settings {
        let mut s = super::testing::settings(dir);
        for (k, v) in extra {
            s.env.insert((*k).into(), (*v).into());
        }
        s
    }

    /// A fake pi on `lines` in a new folder, a host on `pool` (or the folder's own), and the host's events.
    fn rpc_host(
        lines: &[&str],
        pool: Option<Arc<Pool>>,
    ) -> (PathBuf, PiHost, mpsc::UnboundedReceiver<Value>) {
        super::testing::host(lines, pool)
    }

    const REPLY: &str = r#"{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"Done."}],"usage":{"input":120,"output":9,"cacheRead":40}}}"#;

    fn kinds(events: &[Value]) -> Vec<String> {
        events.iter().map(|e| text_of(&e["kind"])).collect()
    }

    fn sessions(dir: &std::path::Path) -> Vec<String> {
        std::fs::read_to_string(dir.join("args.log"))
            .unwrap()
            .lines()
            .map(|l| {
                l.split_whitespace()
                    .skip_while(|a| *a != "--session-id")
                    .nth(1)
                    .unwrap_or_default()
                    .to_string()
            })
            .collect()
    }

    fn token_file(dir: &std::path::Path) -> PathBuf {
        PathBuf::from(
            text_of(&logged(dir, "starts.log")[0]["token"])
                .strip_prefix("tico-file:")
                .unwrap(),
        )
    }

    /// Turns that end within the stderr reader's second: each attempt has what pi said in it by the time it lets go of
    /// the process, and nothing of the other's.
    #[tokio::test]
    async fn a_pooled_pis_short_turns_each_have_their_own_stderr() {
        let (dir, host, mut rx) = rpc_host(&[REPLY], None);
        let tails = |rx: &mut mpsc::UnboundedReceiver<Value>, got: Vec<Value>| -> Vec<String> {
            got.into_iter()
                .chain(std::iter::from_fn(|| rx.try_recv().ok()))
                .filter_map(|e| e["stderr_tail"].as_str().map(String::from))
                .collect()
        };
        for (n, said) in ["nearly full", "one more thing"].iter().enumerate() {
            std::fs::write(
                dir.join(format!("fixture-{n}")),
                format!("ERR {said}\n{REPLY}\n"),
            )
            .unwrap();
        }
        let settings = rpc_settings(&dir, &[]);
        let thread = host.start_thread(&settings);
        host.start_turn(&thread, "hello", None).await.unwrap();
        let got = turn_events(&mut rx).await;
        host.release(true, OWNER, Held::default()).await;
        assert_eq!(
            tails(&mut rx, got).last().map(String::as_str),
            Some("nearly full")
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let next = PiHost::new("acme", host.0.cmd.clone(), tx, host.0.pool.clone());
        next.start();
        next.resume_thread(&thread, &settings);
        next.start_turn(&thread, "again", None).await.unwrap();
        assert!(next.warm());
        let got = turn_events(&mut rx).await;
        next.release(true, OWNER, Held::default()).await;
        let said = tails(&mut rx, got);
        assert_eq!(said.last().map(String::as_str), Some("one more thing"));
        assert!(!said.iter().any(|t| t.contains("nearly full")), "{said:?}");
        host.0.pool.prune(true).await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_threads_turns_share_one_pi_that_waits_in_the_pool_between_attempts_with_its_token_blanked(
    ) {
        let (dir, host, mut rx) = rpc_host(&[REPLY], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[("HUB_TOKEN", "synthetic-turn-1")]));
        for _ in 0..2 {
            host.start_turn(&thread, "hello", None).await.unwrap();
            assert!(
                !host.warm(),
                "the attempt started this pi: its second turn on it is cold too"
            );
            let events = turn_events(&mut rx).await;
            assert!(
                events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
                "{events:?}"
            );
            // Usage is still priced per message, and the newest request is the session's size.
            assert!(events.contains(&json!({"kind": "tokens", "input": 120, "output": 9, "total": 129, "usage": {"input": 160, "cached": 40, "cache_write": 0, "output": 9, "requests": [[120, 40, 9]]}})), "{events:?}");
            assert_eq!(host.context_tokens(&thread), Some(169));
        }
        assert_eq!(logged(&dir, "starts.log").len(), 1);
        // pi reads the attempt's token from a file of its own, never from its environment.
        let file = token_file(&dir);
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "synthetic-turn-1");
        host.release(true, OWNER, Held::default()).await;
        assert_eq!(std::fs::read_to_string(&file).unwrap(), "");
        // The next attempt (a new host) takes the same process, with its own token.
        let (tx, mut rx) = mpsc::unbounded_channel();
        let next = PiHost::new("acme", host.0.cmd.clone(), tx, host.0.pool.clone());
        next.start();
        next.resume_thread(
            &thread,
            &rpc_settings(&dir, &[("HUB_TOKEN", "synthetic-turn-2")]),
        );
        next.start_turn(&thread, "again", None).await.unwrap();
        assert!(next.warm(), "a pi from the pool is warm");
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "turn_completed", "status": "completed"})));
        assert_eq!(
            (
                logged(&dir, "starts.log").len(),
                std::fs::read_to_string(&file).unwrap()
            ),
            (1, "synthetic-turn-2".to_string())
        );
        assert_eq!(sessions(&dir), vec![thread.clone(); 3]);
        next.release(true, OWNER, Held::default()).await;
        // The runner stopping stops it, and its token folder goes with it.
        host.0.pool.prune(true).await;
        assert_eq!(
            std::fs::read_to_string(dir.join("exits.log"))
                .unwrap()
                .trim(),
            text_of(&logged(&dir, "starts.log")[0]["pid"])
        );
        assert!(!file.exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_turn_started_differently_restarts_pi_on_the_same_session_and_a_new_effort_is_set_in_place(
    ) {
        let (dir, host, mut rx) = rpc_host(&[REPLY], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        let turn = |effort: Option<&'static str>| {
            let (host, thread) = (host.clone(), thread.clone());
            async move { host.start_turn(&thread, "hello", effort).await.unwrap() }
        };
        turn(Some("high")).await;
        turn_events(&mut rx).await;
        turn(Some("max")).await;
        turn_events(&mut rx).await;
        assert_eq!(logged(&dir, "starts.log").len(), 1);
        assert!(logged(&dir, "in.jsonl")
            .contains(&json!({"type": "set_thinking_level", "level": "max"})));
        // A new secret, then a new model: each starts pi again, the one before it stopped.
        host.resume_thread(
            &thread,
            &rpc_settings(&dir, &[("LINEAR_API_KEY", "linear-synthetic")]),
        );
        turn(Some("max")).await;
        turn_events(&mut rx).await;
        let mut s = rpc_settings(&dir, &[("LINEAR_API_KEY", "linear-synthetic")]);
        s.model = Some("qwen/qwen3-coder".into());
        host.resume_thread(&thread, &s);
        turn(Some("max")).await;
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "completed"})),
            "{events:?}"
        );
        let starts = logged(&dir, "starts.log");
        assert_eq!(starts.len(), 3);
        assert_eq!(
            std::fs::read_to_string(dir.join("exits.log"))
                .unwrap()
                .lines()
                .collect::<Vec<_>>(),
            vec![text_of(&starts[0]["pid"]), text_of(&starts[1]["pid"])]
        );
        assert_eq!(sessions(&dir), vec![thread.clone(); 4]);
        assert!(std::fs::read_to_string(dir.join("args.log"))
            .unwrap()
            .lines()
            .last()
            .unwrap()
            .contains("--model qwen/qwen3-coder --thinking max"));
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_message_for_a_running_turn_is_a_steer_and_one_pi_had_not_used_runs_on_in_the_same_turn(
    ) {
        for deliver in [true, false] {
            let lines: &[&str] = if deliver {
                &["WAIT", "DELIVER", REPLY]
            } else {
                &["WAIT", REPLY]
            };
            let (dir, host, mut rx) = rpc_host(lines, None);
            let thread = host.start_thread(&rpc_settings(&dir, &[]));
            let turn = host.start_turn(&thread, "hello", None).await.unwrap();
            host.steer(&thread, &turn, "Also check the logs")
                .await
                .unwrap();
            let events = turn_events(&mut rx).await;
            assert_eq!(
                kinds(&events)
                    .iter()
                    .filter(|k| *k == "turn_completed")
                    .count(),
                1,
                "{events:?}"
            );
            assert!(logged(&dir, "in.jsonl")
                .iter()
                .any(|c| c["type"] == "steer" && c["message"] == "Also check the logs"));
            // Steered in after pi's last model call: pi is prompted with it, still in this turn.
            let prompts: Vec<String> = (0..3)
                .filter_map(|n| std::fs::read_to_string(dir.join(format!("prompt-{n}"))).ok())
                .collect();
            assert_eq!(
                prompts,
                if deliver {
                    vec!["hello".to_string()]
                } else {
                    vec!["hello".to_string(), "Also check the logs".into()]
                }
            );
            assert!(
                deliver
                    || logged(&dir, "in.jsonl")
                        .iter()
                        .any(|c| c["type"] == "clear_queue")
            );
            // After the turn, a message is for the next one.
            assert!(matches!(
                host.steer(&thread, &turn, "late").await,
                Err(HostError::SteerRefused(_))
            ));
            host.stop().await;
            std::fs::remove_dir_all(dir).unwrap();
        }
    }

    #[tokio::test]
    async fn an_interrupted_turn_is_aborted_and_its_pi_stays_up() {
        let (dir, host, mut rx) = rpc_host(&["HANG"], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        let turn = host.start_turn(&thread, "hello", None).await.unwrap();
        assert!(host.interrupt(&turn).await.is_empty());
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "turn_completed", "status": "interrupted"})));
        assert!(logged(&dir, "in.jsonl").contains(&json!({"type": "abort"})));
        assert!(!dir.join("exits.log").exists());
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_stop_clears_pis_queue_before_its_abort_so_no_queued_steer_starts_a_turn() {
        let (dir, host, mut rx) = rpc_host(&["HANG"], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        let turn = host.start_turn(&thread, "hello", None).await.unwrap();
        // Longer than any cap a notice could put on it: the runner gets it whole.
        let long = format!("Also check the logs. {}", "Acme renewal line. ".repeat(200));
        host.steer(&thread, &turn, &long).await.unwrap();
        assert_eq!(host.interrupt(&turn).await, [long]);
        let events = turn_events(&mut rx).await;
        assert!(
            events.contains(&json!({"kind": "turn_completed", "status": "interrupted"})),
            "{events:?}"
        );
        let sent: Vec<String> = logged(&dir, "in.jsonl")
            .iter()
            .map(|c| text_of(&c["type"]))
            .filter(|t| t == "clear_queue" || t == "abort")
            .collect();
        assert_eq!(sent, ["clear_queue", "abort"]);
        assert!(
            !dir.join("after-abort.log").exists(),
            "pi started the steer after Stop"
        );
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_stop_whose_turn_settles_before_pi_answers_never_aborts_the_next_turn() {
        // pi settles the stopped turn and answers its clear_queue only once the next turn has started on the process.
        let (dir, host, mut rx) = rpc_host(&["HANG"], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        let first = host.start_turn(&thread, "hello", None).await.unwrap();
        std::fs::write(dir.join("settle-on-clear"), "").unwrap();
        let stopping = tokio::spawn({
            let (host, first) = (host.clone(), first.clone());
            async move { host.interrupt(&first).await }
        });
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "turn_completed", "status": "interrupted"})));
        let next = host.start_turn(&thread, "next", None).await.unwrap();
        assert!(stopping.await.unwrap().is_empty());
        // pi reads its commands in order: once it answers this, it has read anything sent before it.
        let proc = host.inner().procs.get(&thread).cloned().unwrap();
        proc.ask_within(json!({"type": "get_state"}), ASK_TIMEOUT, None)
            .await
            .unwrap();
        assert!(
            !logged(&dir, "in.jsonl").contains(&json!({"type": "abort"})),
            "the first turn's Stop aborted the next turn"
        );
        assert!(host.interrupt(&next).await.is_empty());
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "turn_completed", "status": "interrupted"})));
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_stop_whose_caller_stops_waiting_on_pis_answer_still_ends_the_turn() {
        // pi never answers the clear, and the drive that asked is dropped (a drain) before the abort goes out.
        let (dir, host, mut rx) = rpc_host(&["HANG"], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        let turn = host.start_turn(&thread, "hello", None).await.unwrap();
        std::fs::write(dir.join("hold-clear"), "").unwrap();
        let stopping = tokio::spawn({
            let (host, turn) = (host.clone(), turn.clone());
            async move { host.interrupt(&turn).await }
        });
        // The test runtime runs one task at a time: this lets the Stop run up to its wait for pi's answer.
        tokio::task::yield_now().await;
        stopping.abort();
        let events = turn_events(&mut rx).await;
        assert!(
            kinds(&events)
                .iter()
                .any(|k| k == "turn_completed" || k == "turn_failed"),
            "{events:?}"
        );
        assert!(dir.join("exits.log").exists(), "the fallback stopped pi");
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_message_for_a_turn_being_stopped_is_refused_so_the_runner_carries_it() {
        // pi has not answered the Stop's clear_queue yet: a steer now would go in after the clear, before the abort.
        let (dir, host, mut rx) = rpc_host(&["HANG"], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        let turn = host.start_turn(&thread, "hello", None).await.unwrap();
        std::fs::write(dir.join("hold-clear"), "").unwrap();
        let stopping = tokio::spawn({
            let (host, turn) = (host.clone(), turn.clone());
            async move { host.interrupt(&turn).await }
        });
        // The test runtime runs one task at a time: this lets the Stop run up to its wait for pi's answer.
        tokio::task::yield_now().await;
        assert!(matches!(
            host.steer(&thread, &turn, "Also check the logs").await,
            Err(HostError::SteerRefused(_))
        ));
        // Unanswered, the clear gives up after CLEAR_TIMEOUT and the abort still goes.
        assert!(stopping.await.unwrap().is_empty());
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "turn_completed", "status": "interrupted"})));
        assert!(!dir.join("steer.log").exists());
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn compact_is_pis_compact_and_ends_at_its_compaction_end() {
        let (dir, host, mut rx) = rpc_host(&[REPLY], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        host.compact(&thread, None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(events.contains(&json!({"kind": "tokens", "input": 9000, "output": 700, "total": 9700, "usage": {"input": 9000, "cached": 0, "cache_write": 0, "output": 700, "requests": [[9000, 0, 700]]}})), "{events:?}");
        assert_eq!(
            kinds(&events).iter().rev().nth(1).unwrap(),
            "turn_completed"
        );
        assert!(logged(&dir, "in.jsonl")
            .iter()
            .any(|c| c["type"] == "compact"));
        assert!(host.compacted(&thread));
        assert_eq!(host.context_tokens(&thread), Some(12_000));
        // One pi could not do fails as pi said, and nothing is marked compacted.
        std::fs::write(dir.join("compact-fail"), "").unwrap();
        host.compact(&thread, None).await.unwrap();
        let events = turn_events(&mut rx).await;
        assert!(events.contains(&json!({"kind": "turn_failed", "error": "Compaction failed: Nothing to compact (session too small)", "limit": false})), "{events:?}");
        assert!(!host.compacted(&thread));
        assert_eq!(logged(&dir, "starts.log").len(), 1);
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_pi_that_exits_fails_its_turn_and_the_next_turn_starts_it_again_on_the_same_session()
    {
        let (dir, host, mut rx) = rpc_host(&["EXIT 3"], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        host.start_turn(&thread, "hello", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let failed = events
            .iter()
            .find(|e| e["kind"] == "turn_failed")
            .unwrap_or_else(|| panic!("{events:?}"));
        assert_eq!(
            (&failed["exit_code"], &failed["process_exit"]),
            (&json!(3), &json!(true))
        );
        std::fs::write(dir.join("turn.jsonl"), REPLY).unwrap();
        host.start_turn(&thread, "again", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "turn_completed", "status": "completed"})));
        assert_eq!(logged(&dir, "starts.log").len(), 2);
        assert_eq!(sessions(&dir), vec![thread.clone(); 2]);
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_pi_that_exits_fails_its_turn_though_a_program_it_left_running_holds_its_output() {
        let (dir, host, mut rx) = rpc_host(&[REPLY, "LEAVE", "EXIT 3"], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        host.start_turn(&thread, "hello", None).await.unwrap();
        let events = turn_events(&mut rx).await;
        let left: i32 = std::fs::read_to_string(dir.join("left.log"))
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        // SAFETY: a plain signal to the program this test's own pi started.
        let held = unsafe { libc::kill(left, libc::SIGKILL) } == 0;
        assert!(held, "the program it left had already ended");
        let kinds = kinds(&events);
        assert!(kinds.iter().any(|k| k == "turn_failed"), "{events:?}");
        assert!(
            events.iter().any(|e| e.to_string().contains("Done.")),
            "what pi wrote before it exited is kept: {events:?}"
        );
        host.stop().await;
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// The program `DETACH` started, once it runs.
    async fn detached(dir: &std::path::Path) -> i32 {
        for _ in 0..500 {
            if let Ok(pid) = std::fs::read_to_string(dir.join("left.log"))
                .unwrap_or_default()
                .trim()
                .parse()
            {
                return pid;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        panic!("the fake pi started no program");
    }

    /// Whether `pid` can still be signalled: the program is no child of this test's, so once it ended and was reaped by
    /// whoever took it in, it cannot.
    async fn ends(pid: i32) -> bool {
        for _ in 0..250 {
            // SAFETY: signal 0 only asks whether the process is there.
            if unsafe { libc::kill(pid, 0) } != 0 {
                return true;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        false
    }

    #[tokio::test]
    async fn a_stop_ends_what_a_command_started_in_a_session_of_its_own_and_says_so() {
        let (dir, host, mut rx) = rpc_host(&["DETACH", "HANG"], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        let turn = host.start_turn(&thread, "hello", None).await.unwrap();
        let left = detached(&dir).await;
        host.interrupt(&turn).await;
        turn_events(&mut rx).await;
        host.stop().await;
        let gone = ends(left).await;
        if !gone {
            // SAFETY: a plain signal to the program this test's own pi started.
            unsafe { libc::kill(left, libc::SIGKILL) };
        }
        assert!(gone, "the program ran on after the stop");
        let reports = host.take_reports();
        assert_eq!(reports.len(), 1, "{reports:?}");
        assert_eq!(reports[0]["leftover_processes"]["count"], 1, "{reports:?}");
        assert!(host.take_reports().is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_kept_pi_keeps_what_it_started_until_the_pool_lets_it_go() {
        let (dir, host, mut rx) = rpc_host(&["DETACH", REPLY], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        host.start_turn(&thread, "hello", None).await.unwrap();
        turn_events(&mut rx).await;
        let left = detached(&dir).await;
        host.release(true, OWNER, Held::default()).await;
        assert!(host.take_reports().is_empty());
        // SAFETY: signal 0 only asks whether the process is there.
        assert_eq!(
            unsafe { libc::kill(left, 0) },
            0,
            "a dev server ended with its turn"
        );
        host.0.pool.prune(true).await;
        let gone = ends(left).await;
        if !gone {
            // SAFETY: a plain signal to the program this test's own pi started.
            unsafe { libc::kill(left, libc::SIGKILL) };
        }
        assert!(gone, "the program ran on after its pi was let go");
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// The host's one pi after its turn: still running, so a stop at `release` is the stop under test.
    fn running_pi(host: &PiHost, events: &[Value]) -> Arc<Proc> {
        let procs: Vec<Arc<Proc>> = host.inner().procs.values().cloned().collect();
        assert_eq!(procs.len(), 1, "{events:?}");
        assert!(procs[0].alive(), "pi had exited before release: {events:?}");
        procs[0].clone()
    }

    /// `pi` has exited by the time `release` returns. Its exit is read from the process, not from the fake's
    /// exits.log: that line is written by its SIGTERM handler, and a stop that has to escalate to SIGKILL after
    /// STOP_GRACE (a starved runner) still stops it, without the line.
    fn stopped(pi: &Proc, dir: &std::path::Path) {
        assert!(
            *pi.exited.borrow(),
            "release returned with pi still running"
        );
        let exits = std::fs::read_to_string(dir.join("exits.log")).unwrap_or_default();
        assert!(exits.lines().count() <= 1, "{exits}");
    }

    #[tokio::test]
    async fn a_kept_pi_is_stopped_once_idle_and_one_whose_turn_failed_is_not_kept() {
        let idle = Arc::new(Pool {
            dir: std::env::temp_dir()
                .join(format!("fake-pi-idle-{}", uuid::Uuid::new_v4().simple())),
            limit: 4,
            idle: Duration::ZERO,
            kept: Mutex::default(),
            ending: Mutex::default(),
        });
        let (dir, host, mut rx) = rpc_host(&[REPLY], Some(idle.clone()));
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        host.start_turn(&thread, "hello", None).await.unwrap();
        let pi = running_pi(&host, &turn_events(&mut rx).await);
        host.release(true, OWNER, Held::default()).await;
        assert!(idle.kept().is_empty());
        stopped(&pi, &dir);
        let (other, host, mut rx) = rpc_host(&[REPLY], None);
        let thread = host.start_thread(&rpc_settings(&other, &[]));
        host.start_turn(&thread, "hello", None).await.unwrap();
        let pi = running_pi(&host, &turn_events(&mut rx).await);
        host.release(false, OWNER, Held::default()).await;
        assert!(host.0.pool.kept().is_empty());
        stopped(&pi, &other);
        for d in [dir, other, idle.dir.clone()] {
            std::fs::remove_dir_all(d).ok();
        }
    }

    /// The first line of the relay's answer to a model call with `token`; None once nothing listens there.
    async fn relay_answer(url: &str, token: &str) -> Option<String> {
        use tokio::io::AsyncReadExt;
        let mut socket = tokio::net::TcpStream::connect(
            url.trim_start_matches("http://").split('/').next().unwrap(),
        )
        .await
        .ok()?;
        let request = format!("POST /gateway/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\nContent-Length: 2\r\n\r\n{{}}");
        socket.write_all(request.as_bytes()).await.ok()?;
        let mut out = String::new();
        socket.read_to_string(&mut out).await.ok()?;
        out.lines().next().map(String::from)
    }

    #[tokio::test]
    async fn a_gateway_pi_keeps_its_relay_between_turns_closed_to_calls_and_both_go_when_it_is_evicted(
    ) {
        const GATEWAY: &str = "http://127.0.0.1:9/v1/gateway";
        let relay = crate::gateway_relay::start(GATEWAY, "tgw-synthetic-1".into(), None)
            .await
            .unwrap();
        let (url, token) = (relay.url.clone(), relay.token.clone());
        let (dir, host, mut rx) = rpc_host(&[REPLY], None);
        let pool = host.0.pool.clone();
        let agent = dir.join("agent").display().to_string();
        let gateway = |hub: &str| {
            let mut s = rpc_settings(
                &dir,
                &[
                    ("HUB_TOKEN", hub),
                    (GATEWAY_URL_ENV, &url),
                    (GATEWAY_KEY_ENV, &token),
                    (GATEWAY_DIR_ENV, &agent),
                ],
            );
            s.model = Some("tico-medium-1.0".into());
            s
        };
        let thread = host.start_thread(&gateway("synthetic-turn-1"));
        host.start_turn(&thread, "hello", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "turn_completed", "status": "completed"})));
        // During a turn the relay passes calls on (nothing answers at GATEWAY).
        assert_eq!(
            relay_answer(&url, &token).await.as_deref(),
            Some("HTTP/1.1 502 Bad Gateway")
        );
        let back = host
            .release(
                true,
                OWNER,
                Held {
                    user: None,
                    relay: Some(relay),
                },
            )
            .await;
        assert!(back.is_empty(), "the kept pi takes the relay");
        // Between turns it refuses every call, its own token or not.
        assert_eq!(
            relay_answer(&url, &token).await.as_deref(),
            Some("HTTP/1.1 503 Service Unavailable")
        );
        assert!(pool.reclaim("acme\nchat:other").is_none());
        // The conversation's next attempt reclaims it, resumes it with its own key, and runs on the same pi.
        let mut held = pool.reclaim(OWNER).unwrap();
        assert!(pool.reclaim(OWNER).is_none());
        let relay = held.relay.as_mut().unwrap();
        assert!(
            !relay.resume(
                "https://elsewhere.example/v1/gateway",
                "tgw-synthetic-2".into(),
                None
            ),
            "another Gateway takes a relay of its own"
        );
        assert!(relay.resume(GATEWAY, "tgw-synthetic-2".into(), None));
        assert_eq!(
            (relay.url.as_str(), relay.token.as_str()),
            (url.as_str(), token.as_str())
        );
        assert_eq!(
            relay_answer(&url, &token).await.as_deref(),
            Some("HTTP/1.1 502 Bad Gateway")
        );
        let (tx, mut rx) = mpsc::unbounded_channel();
        let next = PiHost::new("acme", host.0.cmd.clone(), tx, pool.clone());
        next.start();
        next.resume_thread(&thread, &gateway("synthetic-turn-2"));
        next.start_turn(&thread, "again", None).await.unwrap();
        assert!(turn_events(&mut rx)
            .await
            .contains(&json!({"kind": "turn_completed", "status": "completed"})));
        assert_eq!(logged(&dir, "starts.log").len(), 1, "one pi for both turns");
        assert!(next.release(true, OWNER, held).await.is_empty());
        assert_eq!(
            relay_answer(&url, &token).await.as_deref(),
            Some("HTTP/1.1 503 Service Unavailable")
        );
        // A turn short of a turn user stops the idle pi and gets its user; its relay is stopped, its token useless.
        assert!(pool.evict().await);
        assert!(!pool.evict().await, "nothing else holds a user");
        assert_eq!(relay_answer(&url, &token).await, None);
        assert_eq!(
            std::fs::read_to_string(dir.join("exits.log"))
                .unwrap()
                .trim(),
            text_of(&logged(&dir, "starts.log")[0]["pid"])
        );
        assert!(pool.kept().is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn a_leased_pi_is_kept_only_with_its_user_and_relay_and_hands_them_back_when_not_kept() {
        let relay = crate::gateway_relay::start(
            "http://127.0.0.1:9/v1/gateway",
            "tgw-synthetic".into(),
            None,
        )
        .await
        .unwrap();
        let (url, token) = (relay.url.clone(), relay.token.clone());
        let (dir, host, mut rx) = rpc_host(&[REPLY], None);
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        host.start_turn(&thread, "hello", None).await.unwrap();
        turn_events(&mut rx).await;
        // A turn that failed keeps nothing: the relay goes back to the attempt, which stops it.
        let mut back = host
            .release(
                false,
                OWNER,
                Held {
                    user: None,
                    relay: Some(relay),
                },
            )
            .await;
        assert!(back.relay.is_some() && host.0.pool.kept().is_empty());
        assert_eq!(
            relay_answer(&url, &token).await.as_deref(),
            Some("HTTP/1.1 502 Bad Gateway")
        );
        back.relay.as_mut().unwrap().stop().await;
        // A process that runs as a leased user and comes back without its user and relay is not kept either.
        let leased = host.0.pool.home().unwrap();
        let proc = Proc {
            key: String::new(),
            unit: None,
            stdin: mpsc::unbounded_channel().0,
            stopper: super::super::Stopper(mpsc::unbounded_channel().0),
            exited: watch::channel(false).1,
            lease: crate::warm::LeaseToken::new(leased.clone(), Some((10100, 10002)), STOP_GRACE),
            identity: Some((10100, 10002)),
            sink: Default::default(),
            stderr: Default::default(),
            sweep: Mutex::default(),
            _live_mark: turn_sweep::LiveMark::new(""),
            live: Mutex::default(),
        };
        host.inner().procs.insert(thread.clone(), Arc::new(proc));
        assert!(host.release(true, OWNER, Held::default()).await.is_empty());
        assert!(host.0.pool.kept().is_empty() && !leased.exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn models_efforts_usage_and_keys_follow_the_python_host() {
        assert_eq!(model_for(None), "deepseek/deepseek-v4.1-flash");
        assert_eq!(model_for(Some("default")), "deepseek/deepseek-v4.1-flash");
        assert_eq!(model_for(Some("qwen/qwen3-coder")), "qwen/qwen3-coder");
        // The meeting model on OpenRouter (backend/providers.py OPENROUTER_MEETING_MODEL).
        assert_eq!(
            model_for(Some("minimax-m3.1-flash")),
            "minimax/minimax-m3.1-flash"
        );
        assert_eq!(
            (
                effort_for(Some("Medium")),
                effort_for(Some("high")),
                effort_for(Some("max")),
                effort_for(None)
            ),
            ("low", "high", "max", "low")
        );
        assert_eq!(
            usage_tokens(&json!({"promptTokens": "7", "output": 0, "completion_tokens": 3})),
            (7, 3, 10)
        );
        assert_eq!(
            usage_increment(&json!({"input": 5, "cacheRead": 4, "cacheWrite": 1, "output": 2})),
            json!({"input": 10, "cached": 4, "cache_write": 1, "output": 2, "requests": [[6, 4, 2]]})
        );
        let mut env = Env::new();
        assert_eq!(openrouter_key(&env, false), "");
        env.insert("OPENROUTER_API_KEY".into(), " k ".into());
        assert_eq!(openrouter_key(&env, false), "k");
        assert_eq!(model_names()[0], "deepseek-v4-pro");
    }

    #[tokio::test]
    async fn process_stops_if_host_stopped_cleans_home_on_spawn_error_and_drop_kills_proc() {
        // 1. Spawn error removes the allocated token home directory.
        let dir =
            std::env::temp_dir().join(format!("pi-spawn-err-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let pool = Arc::new(Pool::new(dir.join("homes"), 4));
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = PiHost::new(
            "acme",
            vec![dir.join("missing-pi-binary").display().to_string()],
            tx,
            pool.clone(),
        );
        host.start();
        let thread = host.start_thread(&rpc_settings(&dir, &[]));
        assert!(host.start_turn(&thread, "hi", None).await.is_err());
        let leftover: Vec<_> = std::fs::read_dir(dir.join("homes"))
            .map(|rd| rd.collect())
            .unwrap_or_default();
        assert!(
            leftover.is_empty(),
            "spawn error leaked home directory: {leftover:?}"
        );

        // 2. Drop for Proc terminates a still-live process and removes its home directory.
        let home = pool.home().unwrap();
        let mut cmd = tokio::process::Command::new("/bin/sleep");
        cmd.arg("60")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        super::super::new_group(&mut cmd);
        let child = cmd.spawn().unwrap();
        let pid = child.id().unwrap() as i32;
        let (stopper, _exited) = super::super::own(child);
        let proc = Proc {
            key: String::new(),
            unit: None,
            stdin: mpsc::unbounded_channel().0,
            stopper,
            exited: watch::channel(false).1,
            lease: crate::warm::LeaseToken::new(home.clone(), None, STOP_GRACE),
            identity: None,
            sink: Default::default(),
            stderr: Default::default(),
            sweep: Mutex::default(),
            _live_mark: turn_sweep::LiveMark::new(""),
            live: Mutex::default(),
        };
        drop(proc);
        assert!(!home.exists(), "Drop must remove home dir");
        let by = Instant::now() + Duration::from_secs(3);
        while Instant::now() < by {
            // SAFETY: signal 0 only checks process existence.
            if unsafe { libc::kill(pid, 0) } != 0 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert_ne!(
            unsafe { libc::kill(pid, 0) },
            0,
            "Drop for Proc must terminate live child process"
        );

        // 3. `process()` re-checks `inner.up` and stops the taken/spawned process instead of inserting into procs.
        let (dir2, host2, mut rx2) = rpc_host(&[REPLY], None);
        let thread2 = host2.start_thread(&rpc_settings(&dir2, &[]));
        host2.start_turn(&thread2, "hi", None).await.unwrap();
        turn_events(&mut rx2).await;
        let t = host2.inner().threads.get(&thread2).cloned().unwrap();
        // Put the running process back in the pool, then stop the host and call `process()`.
        host2.release(true, OWNER, Held::default()).await;
        host2.stop().await;
        assert!(host2.process(&thread2, &t, "low").await.is_err());
        assert!(host2.inner().procs.is_empty());
        assert!(host2.0.pool.kept().is_empty());
        let _ = std::fs::remove_dir_all(&dir);
        let _ = std::fs::remove_dir_all(&dir2);
    }

    #[tokio::test]
    async fn an_ask_whose_check_fails_under_the_lock_is_never_sent() {
        let dir =
            std::env::temp_dir().join(format!("pi-ask-when-{}", uuid::Uuid::new_v4().simple()));
        let (stdin, mut sent) = mpsc::unbounded_channel();
        let proc = Proc {
            key: String::new(),
            unit: None,
            stdin,
            stopper: super::super::Stopper(mpsc::unbounded_channel().0),
            exited: watch::channel(true).1,
            lease: crate::warm::LeaseToken::new(dir, None, STOP_GRACE),
            identity: None,
            sink: Default::default(),
            stderr: Default::default(),
            sweep: Mutex::default(),
            _live_mark: turn_sweep::LiveMark::new(""),
            live: Mutex::new(Live {
                dead: true,
                ..Default::default()
            }),
        };
        let got = proc
            .ask_when(json!({"type": "steer"}), ASK_TIMEOUT, |live| {
                live.run.is_some()
            })
            .await;
        assert_eq!(got.unwrap_err(), TURN_ENDED);
        assert!(sent.try_recv().is_err(), "nothing reaches pi");
        assert!(proc.live().asks.is_empty());
    }

    #[tokio::test]
    async fn a_steer_acknowledged_after_a_newer_turn_starts_is_delivered_once_and_clears_nothing() {
        let dir =
            std::env::temp_dir().join(format!("pi-steer-scope-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let fake = dir.join("fake-pi");
        // Fake pi: logs every incoming command to `cmds.jsonl`. On `prompt`, emits `response` and stays active until
        // `steer` arrives; on `steer`, IMMEDIATELY settles turn 1 BEFORE answering `steer` once turn 2's prompt has
        // arrived (reproducing the race where turn 1 settles and turn 2 starts while `steer` is in flight).
        crate::util::write_script(
            &fake,
            r#"#!/usr/bin/env python3
import json, os, sys
logs = os.environ["FAKE_PI_DIR"]
def log(msg):
    with open(os.path.join(logs, "cmds.jsonl"), "a") as f:
        f.write(json.dumps(msg) + "\n")
pending_steer_id = None
prompts = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    log(msg)
    t = msg.get("type")
    mid = msg.get("id", "")
    if t == "prompt":
        prompts += 1
        print(json.dumps({"type": "response", "id": mid, "command": "prompt", "success": True, "data": {}}), flush=True)
        if prompts == 2 and pending_steer_id is not None:
            # Answer turn 1's steer AFTER turn 2 has already started!
            print(json.dumps({"type": "response", "id": pending_steer_id, "command": "steer", "success": True, "data": {}}), flush=True)
            pending_steer_id = None
    elif t == "steer":
        pending_steer_id = mid
        # Settle turn 1 before answering steer.
        print(json.dumps({"type": "agent_settled", "aborted": False}), flush=True)
    elif t == "clear_queue":
        print(json.dumps({"type": "response", "id": mid, "command": "clear_queue", "success": True, "data": {"steering": [], "followUp": []}}), flush=True)
    elif t == "abort":
        print(json.dumps({"type": "agent_settled", "aborted": True}), flush=True)
"#,
        );
        let pool = Arc::new(Pool::new(dir.join("homes"), 4));
        let (tx, mut rx) = mpsc::unbounded_channel();
        let host = PiHost::new("acme", vec![fake.display().to_string()], tx, pool);
        host.start();
        let mut settings = rpc_settings(&dir, &[]);
        settings
            .env
            .insert("FAKE_PI_DIR".into(), dir.display().to_string());
        let thread = host.start_thread(&settings);
        let turn1 = host.start_turn(&thread, "first", None).await.unwrap();
        // Wait for turn 1 to confirm.
        while let Ok(Some(ev)) = tokio::time::timeout(Duration::from_secs(5), rx.recv()).await {
            if ev["kind"] == "thread_confirmed" {
                break;
            }
        }
        // Start steering turn 1 in the background: fake pi will settle turn 1 and hold the steer response until turn 2 starts.
        let h2 = host.clone();
        let th2 = thread.clone();
        let t1 = turn1.clone();
        let steer_task = tokio::spawn(async move { h2.steer(&th2, &t1, "late steer").await });
        // Wait for turn 1 to finish.
        turn_events(&mut rx).await;
        // Start turn 2 on the same process; this causes fake pi to finally reply to turn 1's steer.
        let turn2 = host.start_turn(&thread, "second", None).await.unwrap();
        assert_ne!(turn1, turn2);
        // pi took turn 1's steer (read in, or queued for turn 2): it is delivered, never given back to be sent again,
        // and no `clear_queue` goes in during turn 2.
        assert!(matches!(
            tokio::time::timeout(Duration::from_secs(5), steer_task)
                .await
                .unwrap()
                .unwrap(),
            Ok(())
        ));
        // Also verify a stale-turn steer against turn 2 is refused without sending `steer`.
        assert!(matches!(
            host.steer(&thread, &turn1, "stale").await,
            Err(HostError::SteerRefused(_))
        ));
        let cmds: Vec<Value> = std::fs::read_to_string(dir.join("cmds.jsonl"))
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert!(
            !cmds.iter().any(|c| c["type"] == "clear_queue"),
            "unscoped clear_queue must not be sent while turn 2 is running: {cmds:?}"
        );
        assert!(
            !cmds
                .iter()
                .any(|c| c["type"] == "steer" && c["message"] == "stale"),
            "stale-turn steer must never reach pi: {cmds:?}"
        );
        host.stop().await;
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn proc_stop_blanks_lease_token_before_sigterm_and_pool_prune_awaits_background_ends() {
        // 1. Proc::stop blanks `lease-token` BEFORE sending SIGTERM.
        let dir = std::env::temp_dir().join(format!("pi-revoke-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&dir).unwrap();
        let fake = dir.join("fake-pi");
        crate::util::write_script(
            &fake,
            r#"#!/usr/bin/env python3
import os, signal, sys, time
tok_path = os.environ["HUB_TOKEN"].removeprefix("tico-file:")
out_path = os.environ["TOKEN_AT_TERM"]
def on_term(*_):
    try:
        val = open(tok_path).read()
    except Exception as e:
        val = f"ERR:{e}"
    with open(out_path, "w") as f:
        f.write(val)
    os._exit(0)
signal.signal(signal.SIGTERM, on_term)
with open(os.environ["READY_FILE"], "w") as f:
    f.write("ready")
while True:
    time.sleep(0.1)
"#,
        );
        let pool = Arc::new(Pool::new(dir.join("homes"), 4));
        let (tx, _rx) = mpsc::unbounded_channel();
        let host = PiHost::new("acme", vec![fake.display().to_string()], tx, pool.clone());
        host.start();
        let mut settings = rpc_settings(&dir, &[]);
        settings
            .env
            .insert("HUB_TOKEN".into(), "secret-tok-pi".into());
        settings.env.insert(
            "TOKEN_AT_TERM".into(),
            dir.join("at-term").display().to_string(),
        );
        settings
            .env
            .insert("READY_FILE".into(), dir.join("ready").display().to_string());
        let thread = host.start_thread(&settings);
        let t = host.inner().threads.get(&thread).cloned().unwrap();
        let proc = host.process(&thread, &t, "low").await.unwrap();
        let by = Instant::now() + Duration::from_secs(5);
        while !dir.join("ready").exists() {
            assert!(Instant::now() < by, "fake pi did not start");
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        proc.stop(None).await;
        assert_eq!(
            std::fs::read_to_string(dir.join("at-term")).unwrap(),
            "",
            "lease-token must be blanked before SIGTERM"
        );

        // 2. Pool::prune(true) awaits background tasks spawned by Pool::prune(false).
        let idle = Arc::new(Pool {
            dir: dir.join("idle-homes"),
            limit: 4,
            idle: Duration::ZERO,
            kept: Mutex::default(),
            ending: Mutex::default(),
        });
        let relay =
            crate::gateway_relay::start("http://127.0.0.1:9/v1/gateway", "tgw-test".into(), None)
                .await
                .unwrap();
        let url = relay.url.clone();
        let token = relay.token.clone();
        let home = idle.home().unwrap();
        let dummy = Arc::new(Proc {
            key: String::new(),
            unit: None,
            stdin: mpsc::unbounded_channel().0,
            stopper: super::super::Stopper(mpsc::unbounded_channel().0),
            exited: watch::channel(true).1,
            lease: crate::warm::LeaseToken::new(home, None, STOP_GRACE),
            identity: None,
            sink: Default::default(),
            stderr: Default::default(),
            sweep: Mutex::default(),
            _live_mark: turn_sweep::LiveMark::new(""),
            live: Mutex::new(Live {
                dead: true,
                ..Default::default()
            }),
        });
        idle.kept().insert(
            "thr-bg".into(),
            Kept {
                proc: dummy,
                used: Instant::now() - Duration::from_secs(10),
                owner: OWNER.into(),
                held: Held {
                    user: None,
                    relay: Some(relay),
                },
            },
        );
        idle.prune(false).await;
        assert!(idle.kept().is_empty());
        // `prune(true)` must wait until the spawned `k.end()` finishes stopping the relay.
        idle.prune(true).await;
        assert!(idle.ending.lock().unwrap().is_empty());
        assert_eq!(relay_answer(&url, &token).await, None);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
