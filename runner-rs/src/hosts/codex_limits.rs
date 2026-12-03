//! Codex's usage-limit readings, as T3 Code reads them (github.com/pingdotgg/t3code
//! apps/server/src/provider/codexUsageLimits.ts at b3b67b31860d, MIT, Copyright (c) 2026 T3 Tools Inc.).
//!
//! `account/rateLimits/updated` is partial: a field it leaves out keeps the session's earlier value. A snapshot whose
//! `limitId` is not `codex` is one model's own allowance (GPT-5.3-Codex-Spark's, say), never the plan's 5-hour or
//! weekly window. Where a proxy strips the snapshot, Codex's own "Try again at" text is the only reset left.

use std::sync::OnceLock;

use regex::Regex;
use serde_json::{json, Map, Value};

const SESSION_MINS: u64 = 5 * 60;
const WEEK_MINS: u64 = 7 * 24 * 60;
const MONTH_MINS: u64 = 30 * 24 * 60;

/// Whether a snapshot is the plan's own allowance; older CLIs send no `limitId`.
fn is_plan(snapshot: &Value) -> bool {
    match &snapshot["limitId"] {
        Value::String(id) => id.is_empty() || id == "codex",
        Value::Null | Value::Bool(false) => true,
        _ => false,
    }
}

/// T3 Code `mergeCodexRateLimits`: the session's snapshot after `update`, field by field. A model's own snapshot leaves
/// it as it was.
pub(crate) fn merge(previous: Option<&Value>, update: &Value) -> Option<Value> {
    if !update.is_object() || !is_plan(update) {
        return previous.cloned();
    }
    let Some(previous) = previous else {
        return Some(update.clone());
    };
    let mut merged: Map<String, Value> = previous.as_object().cloned().unwrap_or_default();
    for field in [
        "limitId",
        "planType",
        "rateLimitReachedType",
        "primary",
        "secondary",
        "individualLimit",
    ] {
        if let Some(v) = update.get(field) {
            merged.insert(field.into(), v.clone());
        }
    }
    Some(Value::Object(merged))
}

/// T3 Code `isoFromEpochSeconds`: a positive, finite epoch second, else no reset.
fn reset_of(value: &Value) -> Value {
    match value.as_f64() {
        Some(s) if value.is_number() && s.is_finite() && s > 0.0 => crate::util::iso(value),
        _ => Value::Null,
    }
}

/// T3 Code `codexRateLimitsToWindows`, as the runner's `rate_limits` event fields: `primary` and `secondary` are
/// positions, and without `windowDurationMins` a paid plan's are 5-hour and weekly, Free's and Go's primary monthly. A
/// window with no finite figure is left out, so it blanks nothing.
pub(crate) fn windows(snapshot: &Value) -> Vec<Value> {
    if !is_plan(snapshot) {
        return Vec::new();
    }
    let monthly = ["free", "go"].contains(&snapshot["planType"].as_str().unwrap_or_default());
    let positions = [
        (
            &snapshot["primary"],
            if monthly { MONTH_MINS } else { SESSION_MINS },
        ),
        (&snapshot["secondary"], WEEK_MINS),
    ];
    let mut out = Vec::new();
    for (window, fallback) in positions {
        let used = &window["usedPercent"];
        let Some(percent) = used.as_f64().filter(|p| used.is_number() && p.is_finite()) else {
            continue;
        };
        let minutes = match &window["windowDurationMins"] {
            Value::Number(n) => Value::Number(n.clone()),
            _ => json!(fallback),
        };
        // clampPercent: a reading past either end is the end.
        let used_percent = if (0.0..=100.0).contains(&percent) {
            used.clone()
        } else {
            json!(percent.clamp(0.0, 100.0))
        };
        out.push(
            json!({"used_percent": used_percent, "window_minutes": minutes,
                        "resets_at": reset_of(&window["resetsAt"]),
                        "plan_type": snapshot.get("planType").cloned().unwrap_or(Value::Null)}),
        );
    }
    out
}

/// T3 Code `codexRateLimitsToUpdate`: the windows of `snapshot` that differ from `previous`'s. Token ticks repeat
/// session-cached limits, which must not be reported again as fresh readings.
pub(crate) fn changed(snapshot: &Value, previous: Option<&Value>) -> Vec<Value> {
    let before = previous.map(windows).unwrap_or_default();
    windows(snapshot)
        .into_iter()
        .filter(|w| !before.contains(w))
        .collect()
}

fn reset_text_re() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(r"[Tt]ry again at (?:([A-Z][a-z]{2}) (\d{1,2})(?:st|nd|rd|th), (\d{4}) )?(\d{1,2}):(\d{2}) ([AP]M)\.")
            .unwrap()
    })
}

const MONTHS: [&str; 12] = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

/// The zone Codex prints its reset in.
pub(crate) trait Zone {
    /// The local date at `at` (epoch seconds).
    fn date(&self, at: f64) -> (i64, u32, u32);
    /// Each instant that reads as this local wall time: two in a fall-back's repeated hour, none in a spring gap.
    fn instants(&self, y: i64, mo: u32, d: u32, h: u32, mi: u32) -> Vec<f64>;
}

/// The runner's own zone, which Codex inherits (`TZ` is one of env::SETTINGS).
pub(crate) struct Local;

fn local_parts(at: i64) -> libc::tm {
    // SAFETY: localtime_r writes only the `tm` it is given.
    unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        libc::localtime_r(&(at as libc::time_t), &mut tm);
        tm
    }
}

impl Zone for Local {
    fn date(&self, at: f64) -> (i64, u32, u32) {
        let tm = local_parts(at.floor() as i64);
        (
            tm.tm_year as i64 + 1900,
            tm.tm_mon as u32 + 1,
            tm.tm_mday as u32,
        )
    }

    fn instants(&self, y: i64, mo: u32, d: u32, h: u32, mi: u32) -> Vec<f64> {
        let mut out = Vec::new();
        for dst in [0, 1] {
            // SAFETY: mktime reads and normalises only the `tm` it is given.
            let at = unsafe {
                let mut tm: libc::tm = std::mem::zeroed();
                tm.tm_year = (y - 1900) as libc::c_int;
                tm.tm_mon = mo as libc::c_int - 1;
                tm.tm_mday = d as libc::c_int;
                tm.tm_hour = h as libc::c_int;
                tm.tm_min = mi as libc::c_int;
                tm.tm_isdst = dst;
                libc::mktime(&mut tm) as i64
            };
            let back = local_parts(at);
            let same = (
                back.tm_year as i64 + 1900,
                back.tm_mon as u32 + 1,
                back.tm_mday as u32,
            ) == (y, mo, d)
                && (back.tm_hour as u32, back.tm_min as u32) == (h, mi);
            if same && !out.contains(&(at as f64)) {
                out.push(at as f64);
            }
        }
        out
    }
}

/// T3 Code `codexMessageResetAt`: the reset Codex writes into a usage limit's text in its own local time, "Try again
/// at 3:37 PM." for today, else "try again at Nov 11th, 2026 3:37 PM.". `failed_at` fixes today's date. Codex drops the
/// seconds, so the minute after is the first one past the reset; a repeated hour takes its later instant, so a resume
/// never comes early. A reset not after `failed_at` is none.
pub(crate) fn message_reset_at(message: &str, failed_at: f64, zone: &impl Zone) -> Option<String> {
    let m = reset_text_re().captures(message)?;
    let num = |i: usize| m.get(i).and_then(|g| g.as_str().parse::<u32>().ok());
    let (y, mo, d) = match m.get(1) {
        Some(month) => (
            num(3)? as i64,
            MONTHS.iter().position(|n| *n == month.as_str())? as u32 + 1,
            num(2)?,
        ),
        None => zone.date(failed_at),
    };
    let (hour, minute) = (num(4)?, num(5)?);
    if !(1..=12).contains(&hour) || minute > 59 {
        return None;
    }
    let h = hour % 12 + if &m[6] == "PM" { 12 } else { 0 };
    let reset = zone
        .instants(y, mo, d, h, minute)
        .into_iter()
        .reduce(f64::max)?
        + 60.0;
    (reset > failed_at).then(|| crate::util::text_of(&crate::util::iso(&json!(reset))))
}

/// The reset a failure's text names, read on the day it failed (`failed_at`, else `now`), and only while it is still
/// ahead at `now`: a turn settled after midnight must not move today's reset to tomorrow.
fn text_reset(failure: &str, failed_at: Option<f64>, now: f64, zone: &impl Zone) -> Option<String> {
    message_reset_at(failure, failed_at.unwrap_or(now), zone)
        .filter(|at| crate::util::parse_iso(at) > now)
}

/// When a limited turn may run again: the latest reset of every exhausted window the login's readings keep
/// (profiles::limit_reset), else, for Codex, the reset its failure text names.
pub(crate) fn turn_reset(
    profile: &str,
    runtime: &str,
    failure: Option<&str>,
    failed_at: Option<f64>,
    now: f64,
) -> Option<String> {
    crate::profiles::limit_reset(profile, runtime, now).or_else(|| {
        (runtime == "codex")
            .then(|| text_reset(failure?, failed_at, now, &Local))
            .flatten()
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A zone a fixed number of seconds east of UTC.
    struct Offset(i64);

    impl Zone for Offset {
        fn date(&self, at: f64) -> (i64, u32, u32) {
            let t = crate::util::text_of(&crate::util::iso(&json!(at + self.0 as f64)));
            (
                t[0..4].parse().unwrap(),
                t[5..7].parse().unwrap(),
                t[8..10].parse().unwrap(),
            )
        }

        fn instants(&self, y: i64, mo: u32, d: u32, h: u32, mi: u32) -> Vec<f64> {
            let stamp = format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:00Z");
            let at = crate::util::parse_iso(&stamp);
            // parse_iso reads month 13 as next year's January: only a stamp that comes back the same is a time.
            if crate::util::text_of(&crate::util::iso(&json!(at)))[..19] != stamp[..19] {
                return Vec::new();
            }
            vec![at - self.0 as f64]
        }
    }

    /// A zone whose 01:00 to 02:00 on 2026-11-01 comes twice (UTC-4, then UTC-5), as New York's fall-back.
    struct FallBack;

    impl Zone for FallBack {
        fn date(&self, at: f64) -> (i64, u32, u32) {
            Offset(-4 * 3600).date(at)
        }

        fn instants(&self, y: i64, mo: u32, d: u32, h: u32, mi: u32) -> Vec<f64> {
            let mut out = Offset(-4 * 3600).instants(y, mo, d, h, mi);
            if (y, mo, d, h) == (2026, 11, 1, 1) {
                out.extend(Offset(-5 * 3600).instants(y, mo, d, h, mi));
            }
            out
        }
    }

    fn at(stamp: &str) -> f64 {
        crate::util::parse_iso(stamp)
    }

    #[test]
    fn a_model_snapshot_leaves_the_plans_as_it_was() {
        let plan =
            json!({"limitId": "codex", "primary": {"usedPercent": 10, "windowDurationMins": 300}});
        let model = json!({"limitId": "codex_bengalfox", "primary": {"usedPercent": 100, "windowDurationMins": 300}});
        assert_eq!(merge(Some(&plan), &model), Some(plan.clone()));
        assert_eq!(merge(None, &model), None);
        assert!(windows(&model).is_empty());
        // Older CLIs send no limitId: theirs is the plan's.
        let old = json!({"primary": {"usedPercent": 5, "windowDurationMins": 300}});
        assert_eq!(windows(&old).len(), 1);
    }

    #[test]
    fn a_partial_snapshot_keeps_each_field_it_leaves_out() {
        let first = json!({"limitId": "codex", "planType": "pro",
                           "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 1_900_000_000},
                           "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1_900_500_000}});
        let merged = merge(
            Some(&first),
            &json!({"primary": {"usedPercent": 12, "windowDurationMins": 300}}),
        )
        .unwrap();
        assert_eq!(merged["secondary"], first["secondary"]);
        assert_eq!(merged["planType"], json!("pro"));
        assert_eq!(merged["primary"]["usedPercent"], json!(12));
        // A field sent as null is sent: it clears.
        let cleared = merge(Some(&merged), &json!({"secondary": null})).unwrap();
        assert!(cleared["secondary"].is_null());
        // Only what changed is reported again.
        assert_eq!(
            changed(&merged, Some(&first)),
            vec![
                json!({"used_percent": 12, "window_minutes": 300, "resets_at": null, "plan_type": "pro"})
            ]
        );
        assert!(changed(&merged, Some(&merged)).is_empty());
    }

    #[test]
    fn a_window_with_no_length_takes_its_positions() {
        let paid = json!({"planType": "plus", "primary": {"usedPercent": 1}, "secondary": {"usedPercent": 2}});
        let minutes: Vec<Value> = windows(&paid)
            .iter()
            .map(|w| w["window_minutes"].clone())
            .collect();
        assert_eq!(minutes, vec![json!(300), json!(10080)]);
        let free = json!({"planType": "free", "primary": {"usedPercent": 1}});
        assert_eq!(windows(&free)[0]["window_minutes"], json!(43200));
        // No figure, or not a number: no window. A figure past 100 is 100.
        let odd = json!({"primary": {"usedPercent": "7"}, "secondary": {"usedPercent": 130, "resetsAt": 0}});
        assert_eq!(
            windows(&odd),
            vec![
                json!({"used_percent": 100.0, "window_minutes": 10080, "resets_at": null, "plan_type": null})
            ]
        );
    }

    #[test]
    fn codex_try_again_text_names_the_reset_in_its_own_zone() {
        let east = Offset(2 * 3600);
        // Today's form, at 13:00 local: 15:37 local, plus the minute Codex drops.
        let failed = at("2026-11-28T11:00:00Z");
        let text = "You've hit your usage limit. Upgrade to Pro, or try again at 3:37 PM.";
        assert_eq!(
            message_reset_at(text, failed, &east).as_deref(),
            Some("2026-11-28T13:38:00+00:00")
        );
        // The dated form.
        let dated = "You've hit your usage limit. Try again at Dec 1st, 2026 12:05 AM.";
        assert_eq!(
            message_reset_at(dated, failed, &east).as_deref(),
            Some("2026-11-30T22:06:00+00:00")
        );
        // A time already past is no reset; nor is a month or hour that does not exist, nor other words.
        assert_eq!(
            message_reset_at("Try again at 9:00 AM.", failed, &east),
            None
        );
        assert_eq!(
            message_reset_at("Try again at Foo 1st, 2026 9:00 AM.", failed, &east),
            None
        );
        assert_eq!(
            message_reset_at("Try again at 13:00 PM.", failed, &east),
            None
        );
        assert_eq!(
            message_reset_at("Try again at Feb 30th, 2027 9:00 AM.", failed, &east),
            None
        );
        assert_eq!(message_reset_at("Try again later.", failed, &east), None);
    }

    #[test]
    fn a_reset_is_read_on_the_day_the_turn_failed_not_the_day_it_settled() {
        let east = Offset(2 * 3600);
        let text = "You've hit your usage limit. Try again at 11:59 PM.";
        // Failed at 23:58 local, settled at 00:01 the next day: the reset (00:00) has passed, never tomorrow's 23:59.
        let failed = at("2026-11-28T21:58:00Z");
        let settled = at("2026-11-28T22:01:00Z");
        assert_eq!(text_reset(text, Some(failed), settled, &east), None);
        // Settled before it: the day it failed.
        assert_eq!(
            text_reset(text, Some(failed), failed + 10.0, &east).as_deref(),
            Some("2026-11-28T22:00:00+00:00")
        );
    }

    #[test]
    fn a_repeated_hour_takes_its_later_instant() {
        let failed = at("2026-11-01T04:00:00Z"); // 00:00 at UTC-4
        assert_eq!(
            message_reset_at("try again at 1:30 AM.", failed, &FallBack).as_deref(),
            // 01:30 at UTC-5, not UTC-4's 05:30Z.
            Some("2026-11-01T06:31:00+00:00")
        );
    }

    #[test]
    fn a_limited_codex_turn_with_no_reading_waits_for_its_text() {
        let now = crate::util::epoch_s();
        let profile = "codex-limits-text-only";
        let later = crate::util::iso(&json!(now + 2.0 * 3600.0));
        let local = Local.date(now + 2.0 * 3600.0);
        let stamp = crate::util::text_of(&later);
        // The text in the runner's own zone, two hours on, to the minute.
        let tm = local_parts((now + 2.0 * 3600.0) as i64);
        let (h12, pm) = match tm.tm_hour {
            0 => (12, false),
            h @ 1..=11 => (h, false),
            12 => (12, true),
            h => (h - 12, true),
        };
        let text = format!(
            "You've hit your usage limit. Try again at {} {}th, {} {}:{:02} {}.",
            MONTHS[local.1 as usize - 1],
            local.2,
            local.0,
            h12,
            tm.tm_min,
            if pm { "PM" } else { "AM" }
        );
        let reset =
            turn_reset(profile, "codex", Some(&text), None, now).expect("the text names a reset");
        // To the minute after the one named.
        let named = at(&stamp) - (at(&stamp) % 60.0);
        assert_eq!(at(&reset), named + 60.0, "{text} -> {reset}");
        // Another runtime's text is read by the server's own rules, not Codex's.
        assert_eq!(turn_reset(profile, "claude", Some(&text), None, now), None);
        assert_eq!(turn_reset(profile, "codex", None, None, now), None);
    }
}
