//! What kind of failure ended a turn, read from the harness's own fields first and its words only after.
//!
//! Classes follow T3 Code's provider failures (packages/provider-core/src/server/failure.ts and
//! apps/server/src/orchestration-v2/Adapters/ClaudeAdapterV2.ts at b3b67b31860d, MIT, Copyright (c) 2026 T3 Tools Inc.;
//! NOTICE): `usage_limit`, `provider_error`, `transport_error`, `permission_error`, `validation_error`. A field a
//! harness sets (Claude's `api_error_status`, `terminal_reason`, `error: "authentication_failed"`) decides; the text
//! rules in hosts/mod.rs (`is_limit`, `is_auth_rejected`) are the fallback for what it leaves out.

use std::sync::OnceLock;

use regex::Regex;
use serde_json::{json, Value};

pub const USAGE_LIMIT: &str = "usage_limit";
pub const PROVIDER_ERROR: &str = "provider_error";
pub const TRANSPORT_ERROR: &str = "transport_error";
pub const PERMISSION_ERROR: &str = "permission_error";
pub const VALIDATION_ERROR: &str = "validation_error";

/// The longest wait a gateway's "reset after" may name before it is not believed (profiles::limit_reset's 8 days).
const RESET_MAX_S: f64 = 8.0 * 86400.0;

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Failure {
    pub class: &'static str,
    /// The field that decided it: `api_error_429`, a `terminal_reason`, `authentication_failed`, `request_too_large`.
    pub code: Option<String>,
    /// Whether the same request can succeed later; None when nothing says.
    pub retryable: Option<bool>,
    /// When a usage limit lifts, ISO-8601 UTC, when the failure names it.
    pub resets_at: Option<String>,
    /// The provider is busy for the moment (529 overloaded), not the login's quota.
    pub capacity: bool,
    /// The sign-in is gone: a person must sign in again.
    pub sign_in: bool,
}

impl Failure {
    /// The fields a `turn_failed` event carries for this failure.
    pub fn fields(&self) -> Value {
        let mut out = json!({"class": self.class});
        if let Some(c) = &self.code {
            out["code"] = json!(c);
        }
        if let Some(r) = self.retryable {
            out["retryable"] = json!(r);
        }
        if let Some(at) = &self.resets_at {
            out["resets_at"] = json!(at);
        }
        if self.capacity {
            out["capacity"] = json!(true);
        }
        if self.sign_in {
            out["auth_rejected"] = json!(true);
        }
        out
    }

    pub fn is_limit(&self) -> bool {
        self.class == USAGE_LIMIT
    }
}

fn too_large_status() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"(?i)^\s*(?:(?:API Error|Error|HTTP|status)(?:\s*:)?\s*)?413\b").unwrap()
    })
}

fn too_large_reason() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\b(?:Request Entity|Payload|Content) Too Large\b").unwrap())
}

/// An HTTP 413: the request is bigger than the provider or a gateway takes, and sending the same history again fails
/// the same way, so it is never retried.
pub fn too_large(text: &str) -> bool {
    too_large_status().is_match(text) || too_large_reason().is_match(text)
}

fn reset_after_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| Regex::new(r"\(reset after (?:(\d+)h ?)?(?:(\d+)m ?)?(?:(\d+)s)?\)").unwrap())
}

/// A gateway's own cooldown, "(reset after 1h2m3s)", as the time it ends after `now` (epoch seconds). API-key
/// sessions get no `rate_limit_info`, so this text is the only place their reset is.
pub fn reset_after(text: &str, now: f64) -> Option<String> {
    let c = reset_after_re().captures(text)?;
    let part = |i: usize| {
        c.get(i)
            .and_then(|m| m.as_str().parse::<f64>().ok())
            .unwrap_or(0.0)
    };
    let seconds = part(1) * 3600.0 + part(2) * 60.0 + part(3);
    (seconds > 0.0 && seconds <= RESET_MAX_S)
        .then(|| crate::util::text_of(&crate::util::iso(&json!(now + seconds))))
}

fn unsupported_version_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"^API Error: 400 Claude Code (\d+\.\d+\.\d+) does not support this model; version (\d+\.\d+\.\d+) or newer is required\.").unwrap()
    })
}

pub(super) fn credit_refusal(text: &str) -> bool {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"(?i)\b(?:insufficient credits|credit balance is too low|api_error_402)\b|\b(?:http|api error|status|code)[: ]+402\b|\b402 payment required\b").unwrap()
    })
    .is_match(text)
}

/// Codex refused the approval policy or sandbox Tico starts it with, because a managed `requirements.toml` or the
/// ChatGPT workspace's policy does not allow it (codex_config's ConstraintError::InvalidValue, "is not in the allowed
/// set"; as T3 Code reads it at 8c8a8fc65d, MIT, NOTICE). Every try asks for the same thing, so it is never retried.
/// The reason names the setting and its kind only: the text inside a sandbox's braces can hold paths.
pub fn codex_requirement(text: &str) -> Option<(Failure, String)> {
    static R: OnceLock<Regex> = OnceLock::new();
    let c = R
        .get_or_init(|| {
            Regex::new(r"invalid value for `(approval_policy|sandbox_mode)`: `([A-Za-z]{1,32})(?:\([^`]{0,512}\)| \{[^`]{0,512}\})?` is not in the allowed set ").unwrap()
        })
        .captures(text)?;
    let setting = if &c[1] == "approval_policy" {
        "approval policy"
    } else {
        "sandbox mode"
    };
    let why = format!(
        "Codex's managed requirements on this computer do not allow the {setting} `{}`, which Tico runs Codex with. \
         Ask whoever manages Codex here to allow it (requirements.toml, or the ChatGPT workspace's Codex policy), or \
         run this bot on another computer or model.",
        &c[2]
    );
    let failure = Failure {
        class: VALIDATION_ERROR,
        code: Some("codex_requirements".into()),
        retryable: Some(false),
        ..Default::default()
    };
    Some((failure, why))
}

/// Codex's own words for a 401 while it looks up a ChatGPT login's workspace (codex-cli 0.180
/// `WorkspaceRoutingError::DiscoveryUnauthorized`). Codex passes it on as an I/O error, so no field carries the status:
/// this one fixed phrase is the only place it says the sign-in was refused.
pub const CODEX_ROUTING_REFUSED: &str = "workspace routing discovery unauthorized (401)";

pub fn codex_routing_refused(text: &str) -> bool {
    text.contains(CODEX_ROUTING_REFUSED)
}

/// The class an error's words alone show, for a harness that set no field.
pub fn from_text(runtime: &str, text: &str) -> Failure {
    if too_large(text) {
        return Failure {
            class: VALIDATION_ERROR,
            code: Some("request_too_large".into()),
            retryable: Some(false),
            ..Default::default()
        };
    }
    if super::is_limit(text) {
        return Failure {
            class: USAGE_LIMIT,
            capacity: super::is_capacity(text),
            ..Default::default()
        };
    }
    if super::is_auth_rejected_on(runtime, text) {
        return Failure {
            class: PERMISSION_ERROR,
            sign_in: true,
            retryable: Some(false),
            ..Default::default()
        };
    }
    if super::is_edge_outage(text) {
        return Failure {
            class: TRANSPORT_ERROR,
            ..Default::default()
        };
    }
    Failure {
        class: PROVIDER_ERROR,
        ..Default::default()
    }
}

/// Claude's failed turn, from its `result` and whether an assistant message of the turn said
/// `error: "authentication_failed"` (Claude's own sign-in failure, in any words); `error` is the text the turn fails with and `now` is when the result came.
/// A rejected `rate_limit_info` also supplies quota evidence when no result reports a status.
pub fn claude(
    result: Option<&Value>,
    auth_failed: bool,
    rate_limit_rejected: bool,
    error: &str,
    now: f64,
) -> Failure {
    // An empty `result` leaves the words to `error` (error_text reads `errors` then): the cooldown may be there.
    let text = result
        .and_then(|r| r["result"].as_str())
        .filter(|t| !t.trim().is_empty())
        .unwrap_or(error);
    let status = result.and_then(|r| r["api_error_status"].as_i64());
    let terminal = result
        .and_then(|r| r["terminal_reason"].as_str())
        .filter(|t| !t.is_empty());
    if too_large(text) || too_large(error) || status == Some(413) {
        return Failure {
            class: VALIDATION_ERROR,
            code: Some("request_too_large".into()),
            retryable: Some(false),
            ..Default::default()
        };
    }
    // A refresh another Claude process holds says so in words and is retried first (hosts::is_auth_retryable).
    if auth_failed && !super::is_auth_retryable(error) {
        return Failure {
            class: PERMISSION_ERROR,
            code: Some("authentication_failed".into()),
            retryable: Some(false),
            sign_in: true,
            ..Default::default()
        };
    }
    if status == Some(402) || credit_refusal(text) || credit_refusal(error) {
        return Failure {
            class: USAGE_LIMIT,
            code: status.map(|s| format!("api_error_{s}")),
            retryable: Some(true),
            ..Default::default()
        };
    }
    // A gateway in front of Claude can answer 503 for an upstream 429 rate limit, with its own cooldown.
    let gateway_429 = status == Some(503)
        && terminal == Some("api_error")
        && text.contains("[429]")
        && text.contains("\"rate_limit_error\"");
    if status == Some(429) || gateway_429 || (status.is_none() && rate_limit_rejected) {
        return Failure {
            class: USAGE_LIMIT,
            code: Some("api_error_429".into()),
            retryable: Some(true),
            // The status already says it is a limit: its cooldown may be in the result or only in `errors`.
            resets_at: reset_after(text, now).or_else(|| reset_after(error, now)),
            ..Default::default()
        };
    }
    if status == Some(529) {
        return Failure {
            class: USAGE_LIMIT,
            code: Some("api_error_529".into()),
            retryable: Some(true),
            capacity: true,
            ..Default::default()
        };
    }
    if status == Some(400) && unsupported_version_re().is_match(text) {
        return Failure {
            class: VALIDATION_ERROR,
            code: Some("unsupported_version".into()),
            retryable: Some(false),
            ..Default::default()
        };
    }
    let mut f = from_text("claude", error);
    if f.code.is_none() {
        f.code = status
            .map(|s| format!("api_error_{s}"))
            .or(terminal.map(String::from));
    }
    f
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: f64 = 1_798_761_600.0; // 2027-01-01T00:00:00Z

    fn result(status: i64, text: &str) -> Value {
        json!({"type": "result", "subtype": "success", "is_error": true, "terminal_reason": "api_error",
               "api_error_status": status, "result": text})
    }

    #[test]
    fn provider_credit_refusals_are_recoverable_limits() {
        for (status, text) in [
            (402, "Payment Required"),
            (400, "Credit balance is too low"),
        ] {
            let f = claude(Some(&result(status, text)), false, false, "", NOW);
            assert!(f.is_limit() && !f.capacity, "{f:?}");
            assert_eq!(f.retryable, Some(true));
        }
        for text in [
            "HTTP 402 Payment Required: Insufficient credits",
            "Credit balance is too low",
        ] {
            assert!(from_text("pi", text).is_limit());
        }
    }

    #[test]
    fn a_gateway_cooldown_names_its_reset() {
        let text = "API Error: Request rejected (429) · All credentials for model claude-opus-4-5 are cooling down (reset after 1h30m)";
        let f = claude(Some(&result(429, text)), false, false, text, NOW);
        assert_eq!(
            (f.class, f.retryable, f.resets_at.as_deref()),
            (USAGE_LIMIT, Some(true), Some("2027-01-01T01:30:00+00:00"))
        );
        // A 503 that wraps an upstream 429 rate limit is the same limit, with the gateway's cooldown.
        let wrapped = r#"API Error: 503 [proxy] [429]: {"type":"error","error":{"type":"rate_limit_error","message":"slow down"}} (reset after 45s)"#;
        let f = claude(Some(&result(503, wrapped)), false, false, wrapped, NOW);
        assert_eq!(
            (f.class, f.resets_at.as_deref()),
            (USAGE_LIMIT, Some("2027-01-01T00:00:45+00:00"))
        );
    }

    #[test]
    fn a_limit_shown_only_as_a_status_is_still_a_limit() {
        // No words any text rule knows: only the status says it.
        let f = claude(
            Some(&result(429, "API Error: Request rejected")),
            false,
            false,
            "API Error: Request rejected",
            NOW,
        );
        assert!(f.is_limit() && f.resets_at.is_none(), "{f:?}");
        assert!(!super::super::is_limit("API Error: Request rejected"));
        let busy = claude(
            Some(&result(529, "API Error: Repeated server errors")),
            false,
            false,
            "API Error: Repeated server errors",
            NOW,
        );
        assert!(busy.is_limit() && busy.capacity, "{busy:?}");
    }

    #[test]
    fn a_request_too_large_is_never_retried_whatever_else_it_says() {
        for text in [
            "API Error: 413 {\"error\":{\"type\":\"request_too_large\"}} rate limited, retry after 30 seconds",
            "HTTP 413",
            "<html><title>413 Request Entity Too Large</title></html>",
        ] {
            let f = claude(Some(&result(413, text)), false, false, text, NOW);
            assert_eq!((f.class, f.retryable), (VALIDATION_ERROR, Some(false)), "{text}");
            assert!(!f.is_limit());
            assert_eq!(from_text("codex", text).retryable, Some(false), "{text}");
        }
        assert!(!too_large("Changed 1413 lines"));
    }

    #[test]
    fn an_empty_result_leaves_the_reset_to_the_error_text() {
        let error = "API Error: Request rejected (429) · All credentials for model claude-opus-4-5 are cooling down (reset after 10m)";
        let f = claude(Some(&result(429, "")), false, false, error, NOW);
        assert_eq!(
            f.resets_at.as_deref(),
            Some("2027-01-01T00:10:00+00:00"),
            "{f:?}"
        );
    }

    #[test]
    fn a_429_finds_its_reset_in_any_wording_and_in_either_text() {
        let text = "Request rejected (429) (reset after 1h30m)";
        let f = claude(Some(&result(429, text)), false, false, text, NOW);
        assert_eq!(
            f.resets_at.as_deref(),
            Some("2027-01-01T01:30:00+00:00"),
            "{f:?}"
        );
        // The result names no reset; the `errors` text (the turn's error) does.
        let f = claude(
            Some(&result(429, "API Error: Request rejected (429)")),
            false,
            false,
            "Rate limited (reset after 5m)",
            NOW,
        );
        assert_eq!(
            f.resets_at.as_deref(),
            Some("2027-01-01T00:05:00+00:00"),
            "{f:?}"
        );
    }

    #[test]
    fn a_413_is_no_usage_limit_on_any_runtime() {
        let text = "HTTP 413 Payload Too Large (rate_limit_error)";
        assert!(!super::super::is_limit(text));
        assert!(super::super::is_limit("API Error: 429 (rate_limit_error)"));
    }

    #[test]
    fn a_failed_sign_in_asks_for_a_new_one_however_it_is_worded() {
        let text = "Your Claude session could not be verified.";
        assert!(!super::super::is_auth_rejected(text));
        let f = claude(
            Some(&json!({"is_error": true, "result": text})),
            true,
            false,
            text,
            NOW,
        );
        assert_eq!(
            (f.class, f.sign_in, f.retryable),
            (PERMISSION_ERROR, true, Some(false))
        );
        assert_eq!(f.fields()["auth_rejected"], true);
    }

    #[test]
    fn an_unsupported_claude_version_is_not_retried() {
        let text = "API Error: 400 Claude Code 2.0.1 does not support this model; version 2.1.0 or newer is required.";
        let f = claude(Some(&result(400, text)), false, false, text, NOW);
        assert_eq!(
            (f.class, f.code.as_deref(), f.retryable),
            (VALIDATION_ERROR, Some("unsupported_version"), Some(false))
        );
    }

    #[test]
    fn with_no_field_the_words_decide_as_before() {
        let f = claude(None, false, false, "You've hit your usage limit", NOW);
        assert!(f.is_limit());
        assert!(f.code.is_none());
        let f = claude(
            Some(
                &json!({"is_error": true, "terminal_reason": "budget_exhausted", "result": "stopped"}),
            ),
            false,
            false,
            "stopped",
            NOW,
        );
        assert_eq!(
            (f.class, f.code.as_deref()),
            (PROVIDER_ERROR, Some("budget_exhausted"))
        );
        assert_eq!(
            from_text("claude", "Invalid API key · Please run /login").class,
            PERMISSION_ERROR
        );
        assert_eq!(
            from_text("claude", super::super::tests::CLOUDFLARE_502).class,
            TRANSPORT_ERROR
        );
    }

    #[test]
    fn a_codex_managed_requirement_fails_once_and_names_the_setting() {
        for (text, setting, value) in [
            ("turn/start: invalid thread settings override: invalid value for `approval_policy`: `Granular(GranularApprovalConfig { sandbox_approval: false, rules: false, skill_approval: false, request_permissions: false, mcp_elicitations: true })` is not in the allowed set [Never, OnRequest, UnlessTrusted]", "approval policy", "Granular"),
            ("thread/start: invalid value for `approval_policy`: `Never` is not in the allowed set [OnRequest, UnlessTrusted]", "approval policy", "Never"),
            ("turn/start: invalid value for `sandbox_mode`: `WorkspaceWrite { writable_roots: [\"/private/secret\"] }` is not in the allowed set [ReadOnly]", "sandbox mode", "WorkspaceWrite"),
            ("turn/start: invalid value for `sandbox_mode`: `DangerFullAccess` is not in the allowed set [ReadOnly, WorkspaceWrite]", "sandbox mode", "DangerFullAccess"),
        ] {
            let (f, why) = codex_requirement(text).expect(text);
            assert_eq!(
                (f.class, f.code.as_deref(), f.retryable),
                (VALIDATION_ERROR, Some("codex_requirements"), Some(false)),
                "{text}"
            );
            assert!(why.contains(&format!("{setting} `{value}`")), "{why}");
            assert!(why.contains("requirements.toml"), "{why}");
            assert!(!why.contains("/private/secret"), "{why}");
        }
        for text in [
            "turn/start: unrelated internal codex error with secret=xyz",
            "invalid value for `model`: `gpt-x` is not in the allowed set [gpt-5]",
            "turn/start: app server busy",
        ] {
            assert!(codex_requirement(text).is_none(), "{text}");
        }
    }

    #[test]
    fn a_reset_too_far_or_zero_is_not_believed() {
        assert_eq!(reset_after("(reset after 0s)", NOW), None);
        assert_eq!(reset_after("(reset after 300h)", NOW), None);
        assert_eq!(
            reset_after("(reset after 2m5s)", NOW).as_deref(),
            Some("2027-01-01T00:02:05+00:00")
        );
    }
}
