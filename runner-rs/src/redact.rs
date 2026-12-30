//! Keep the secrets a turn was granted out of what the runner writes down (`runner_support/redact.py`).
//!
//! One redactor per turn holds its granted values and the common ways each turns up (URL-encoded, base64
//! with and without padding, the password half of `user:password`) and replaces them with `••••`, longest
//! match first, in one pass. A turn with nothing worth hiding has no redactor.

use std::borrow::Cow;
use std::collections::BTreeSet;
use std::io::{self, Read, Seek, Write};
use std::path::{Path, PathBuf};
#[cfg(test)]
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock, RwLock, RwLockReadGuard};

use aho_corasick::{AhoCorasick, AhoCorasickBuilder, AhoCorasickKind, Input, MatchKind};
use base64::Engine;
use serde_json::Value;

pub const MASK: &str = "••••";
pub const MIN_LENGTH: usize = 8;
/// The shortest login value (a website password the browser types) that is masked.
pub const LOGIN_MIN_LENGTH: usize = 4;
/// How many authenticator codes a redactor keeps: an old code is worthless.
const CODES_KEPT: usize = 32;
const COMMON: &[&str] = &[
    "localhost",
    "127.0.0.1",
    "production",
    "development",
    "password",
    "username",
    "enabled",
    "disabled",
    "undefined",
    "identity",
    "anonymous",
    "internal",
    "external",
    "default",
    "standard",
    "true",
    "false",
];
const TEXT_LIMIT: u64 = 50_000_000;
const SCAN_CHUNK: usize = 64 * 1024;

/// `urllib.parse.quote(value, safe="")`.
pub fn quote(value: &str) -> String {
    let mut out = String::new();
    for b in value.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'_' | b'.' | b'-' | b'~' => {
                out.push(b as char)
            }
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

fn variants(value: &str) -> BTreeSet<String> {
    let mut forms = BTreeSet::new();
    forms.insert(value.to_string());
    forms.insert(quote(value));
    forms.insert(crate::client::quote_plus(value));
    for text in [
        base64::engine::general_purpose::STANDARD.encode(value.as_bytes()),
        base64::engine::general_purpose::URL_SAFE.encode(value.as_bytes()),
    ] {
        forms.insert(text.trim_end_matches('=').to_string());
        forms.insert(text);
    }
    forms.extend(json_forms(value));
    forms.extend(utf16_forms(value));
    forms
}

/// The value as a JSON string's inside: `/` as is or as `\/`, non-ASCII as is or as `\uXXXX` (lower or upper hex,
/// as encoders write it), and every character as `\uXXXX`. A value only partly `\u`-escaped is not one of them (spec
/// Out: a value split inside itself). Kept step for step with redact.py json_forms.
fn json_forms(value: &str) -> BTreeSet<String> {
    let mut forms = BTreeSet::new();
    for slash in [false, true] {
        for ascii in [false, true] {
            for upper in [false, true] {
                let mut out = String::new();
                for ch in value.chars() {
                    match ch {
                        '"' => out.push_str("\\\""),
                        '\\' => out.push_str("\\\\"),
                        '/' if slash => out.push_str("\\/"),
                        '\u{8}' => out.push_str("\\b"),
                        '\u{c}' => out.push_str("\\f"),
                        '\n' => out.push_str("\\n"),
                        '\r' => out.push_str("\\r"),
                        '\t' => out.push_str("\\t"),
                        c if (c as u32) < 0x20 || (ascii && (c as u32) > 0x7f) => {
                            out.push_str(&unicode_escape(c, upper))
                        }
                        c => out.push(c),
                    }
                }
                forms.insert(out);
            }
        }
    }
    for upper in [false, true] {
        forms.insert(value.chars().map(|c| unicode_escape(c, upper)).collect());
    }
    forms
}

/// `\uXXXX` for one character: two for one past the Basic Multilingual Plane, as JSON writes it (UTF-16 units).
fn unicode_escape(c: char, upper: bool) -> String {
    let mut units = [0u16; 2];
    c.encode_utf16(&mut units)
        .iter()
        .map(|u| {
            if upper {
                format!("\\u{u:04X}")
            } else {
                format!("\\u{u:04x}")
            }
        })
        .collect()
}

/// The value's UTF-16 LE and BE bytes, each byte read as one latin-1 character, the way `holds` reads a file: a UTF-16
/// file, or UTF-16 text in a log line or an event, holding the value matches it. Kept step for step with redact.py
/// utf16_forms.
fn utf16_forms(value: &str) -> BTreeSet<String> {
    let mut le = String::new();
    let mut be = String::new();
    for unit in value.encode_utf16() {
        let [lo, hi] = unit.to_le_bytes();
        le.push(lo as char);
        le.push(hi as char);
        be.push(hi as char);
        be.push(lo as char);
    }
    BTreeSet::from([le, be])
}

fn worth(value: &str) -> bool {
    if value.chars().count() < MIN_LENGTH || COMMON.contains(&value.to_lowercase().as_str()) {
        return false;
    }
    value.chars().collect::<BTreeSet<_>>().len() >= 3
}

/// How many of one value's lines are hidden by themselves: a private key has about fifty.
const LINES_KEPT: usize = 200;

/// The lines of a private key or another encoded value, each hidden by itself too: a program can print them indented,
/// numbered or one at a time. The breaks may be written `\n`, as in a variable or a JSON key file. Only a line that
/// looks encoded counts: a file credential has ordinary lines too, which a repository may hold rightly.
fn encoded_lines(value: &str) -> Vec<String> {
    let encoded = |line: &str| {
        line.len() >= 16
            && line
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"+/=-_".contains(&b))
            && line.bytes().any(|b| b.is_ascii_digit())
            && line.bytes().any(|b| b.is_ascii_uppercase())
            && line.bytes().any(|b| b.is_ascii_lowercase())
    };
    let value = value.replace("\\n", "\n").replace("\\r", "");
    if !value.contains('\n') {
        return vec![];
    }
    value
        .lines()
        .map(str::trim)
        .filter(|l| encoded(l))
        .take(LINES_KEPT)
        .map(String::from)
        .collect()
}

fn values(secrets: &[String]) -> BTreeSet<String> {
    let mut found = BTreeSet::new();
    for value in secrets {
        let value = value.trim();
        if !worth(value) {
            continue;
        }
        found.insert(value.to_string());
        found.extend(encoded_lines(value));
        if let Some((_, tail)) = value.split_once(':') {
            // A tail that began with a space would make every text that ends in one wait (`settled`).
            let tail = tail.trim();
            if !value.contains('\n') && worth(tail) {
                found.insert(tail.to_string());
            }
        }
    }
    found
}

struct Built {
    values: Vec<String>,
    /// Values to hide too, which no matcher holds yet: the next look at a text builds them in (`Redactor::built`).
    fresh: BTreeSet<String>,
    /// The values it knows only because every turn hides them (`hide_everywhere`): another turn's or person's, masked
    /// where they stand whole, but no reason to hold this turn's text back (`settled`).
    others: BTreeSet<String>,
    matcher: Option<Needles>,
    /// The values' UTF-16 LE and BE bytes as raw bytes. `matcher` holds them as latin-1 text, which only `holds` reads
    /// that way; raw bytes need these: a UTF-16 file is left out whatever its first 8000 bytes hold (`file_outcome`),
    /// and a non-ASCII value in UTF-16 is masked in bytes before anything decodes them (`scrub_bytes`).
    wide: Option<Needles>,
}

/// `utf16_forms` as raw bytes: each latin-1 character back to the one byte it stands for.
fn utf16_bytes(value: &str) -> [Vec<u8>; 2] {
    let units: Vec<u16> = value.encode_utf16().collect();
    [
        units.iter().flat_map(|u| u.to_le_bytes()).collect(),
        units.iter().flat_map(|u| u.to_be_bytes()).collect(),
    ]
}

/// Login values the browser types: masked down to `LOGIN_MIN_LENGTH` characters, shorter than other secrets, because
/// a site's password can be short and its holder said it is one.
fn login_values(secrets: &[String]) -> BTreeSet<String> {
    let mut found = values(secrets);
    for value in secrets {
        let value = value.trim();
        if value.chars().count() >= LOGIN_MIN_LENGTH && !value.contains('\n') {
            found.insert(value.to_string());
        }
    }
    found
}

/// How many matchers this thread has built.
#[cfg(test)]
pub(crate) fn builds() -> usize {
    BUILDS.with(std::cell::Cell::get)
}

fn build(secrets: &[String]) -> Built {
    build_values(values(secrets), BTreeSet::new())
}

#[cfg(test)]
thread_local! {
    /// How many matchers this thread has built (`build_values`), for the tests that count them.
    static BUILDS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

/// The automaton every matcher is. Left to choose, aho-corasick builds a DFA for under 100 patterns, and a turn's
/// secrets are a few long ones whose forms (JSON escapes, UTF-16) add up to tens of KB: about 1.5 s per build in a
/// debug build against 50 ms for a contiguous NFA, at every process start. The contiguous NFA searches a little slower;
/// it is what aho-corasick picks itself past 100 patterns. Its state limit is smaller than a noncontiguous NFA's, so
/// patterns past it get a noncontiguous NFA, as aho-corasick's own choice falls back: a matcher that fails to build
/// would leave the secrets unmasked.
const KINDS: [AhoCorasickKind; 2] = [
    AhoCorasickKind::ContiguousNFA,
    AhoCorasickKind::NoncontiguousNFA,
];

/// What `build` gives for the first of `KINDS` it builds, or None when none does.
fn first_built<T, E>(mut build: impl FnMut(AhoCorasickKind) -> Result<T, E>) -> Option<T> {
    KINDS.iter().find_map(|kind| build(*kind).ok())
}

/// A leftmost-longest matcher over `patterns`, of the first of `KINDS` that builds.
fn automaton<P: AsRef<[u8]>>(patterns: &[P]) -> Option<AhoCorasick> {
    first_built(|kind| {
        AhoCorasickBuilder::new()
            .match_kind(MatchKind::LeftmostLongest)
            .kind(Some(kind))
            .build(patterns)
    })
}

/// How many of a form's first bytes the automaton holds.
const HEAD: usize = 32;

/// Finds whole secrets, leftmost-longest. An automaton over every byte of every form costs over ten bytes of memory per
/// byte, and a turn's sign-in tokens are thousands of characters in a dozen forms each: tens of MB for one turn, built
/// anew with every token refreshed. So the automaton holds only where a form may begin (its first `HEAD` bytes), and
/// the rest is compared there.
struct Needles {
    heads: AhoCorasick,
    /// Every form whole, longest first.
    whole: Vec<Vec<u8>>,
    /// Which of them are the turn's own (`open`), by place in `whole`.
    own: Vec<usize>,
}

impl Needles {
    /// None for no forms at all. An empty form is no secret: it is left out. `own` are the ones a text may wait for.
    fn new(forms: impl IntoIterator<Item = Vec<u8>>, own: &BTreeSet<Vec<u8>>) -> Option<Needles> {
        let mut whole: Vec<Vec<u8>> = forms.into_iter().filter(|f| !f.is_empty()).collect();
        if whole.is_empty() {
            return None;
        }
        whole.sort_by_key(|f| std::cmp::Reverse(f.len()));
        let heads: BTreeSet<&[u8]> = whole.iter().map(|f| &f[..f.len().min(HEAD)]).collect();
        let heads = automaton(&heads.into_iter().collect::<Vec<_>>())?;
        let own = (0..whole.len())
            .filter(|&n| own.contains(&whole[n]))
            .collect();
        Some(Needles { heads, whole, own })
    }

    /// The first secret in `data` at or after `from`, the longest of those that begin there.
    fn find(&self, data: &[u8], mut from: usize) -> Option<std::ops::Range<usize>> {
        while let Some(head) = self.heads.find(Input::new(data).range(from..)) {
            let at = head.start();
            if let Some(form) = self.whole.iter().find(|f| data[at..].starts_with(f)) {
                return Some(at..at + form.len());
            }
            from = at + 1;
        }
        None
    }

    fn is_match(&self, data: impl AsRef<[u8]>) -> bool {
        self.find(data.as_ref(), 0).is_some()
    }

    /// Every secret in `data`, each search going on where the last one ended.
    fn find_iter<'a>(
        &'a self,
        data: &'a [u8],
    ) -> impl Iterator<Item = std::ops::Range<usize>> + 'a {
        let mut from = 0;
        std::iter::from_fn(move || {
            let hit = self.find(data, from)?;
            from = hit.end;
            Some(hit)
        })
    }

    /// `data` with every secret masked.
    fn mask(&self, data: &[u8]) -> Vec<u8> {
        let (mut out, mut kept) = (Vec::with_capacity(data.len()), 0);
        for hit in self.find_iter(data) {
            out.extend_from_slice(&data[kept..hit.start]);
            out.extend_from_slice(MASK.as_bytes());
            kept = hit.end;
        }
        out.extend_from_slice(&data[kept..]);
        out
    }

    /// The first place in `starts` where `data` runs out part way through one of the turn's own forms: more text could
    /// complete it.
    fn open(&self, data: &[u8], starts: std::ops::Range<usize>) -> Option<usize> {
        // A form that ends past `data` begins within its last bytes, one fewer than the longest form has.
        let longest = self.own.first().map_or(0, |&n| self.whole[n].len());
        let first = (data.len() + 1).saturating_sub(longest);
        (starts.start.max(first)..starts.end).find(|&at| {
            let rest = &data[at..];
            self.own
                .iter()
                .map(|&n| &self.whole[n])
                .any(|f| f.len() > rest.len() && f.starts_with(rest))
        })
    }

    /// The longest form's length.
    fn longest(&self) -> usize {
        self.whole.first().map_or(0, Vec::len)
    }
}

/// A matcher for values already chosen (`values` or `login_values`), not filtered again. `others` of them are not the
/// turn's own (`Built::others`).
fn build_values(chosen: BTreeSet<String>, others: BTreeSet<String>) -> Built {
    #[cfg(test)]
    BUILDS.with(|n| n.set(n.get() + 1));
    let mut vals: Vec<String> = chosen.into_iter().collect();
    vals.sort_by_key(|b| std::cmp::Reverse(b.len()));
    let (mut forms, mut own) = (BTreeSet::new(), BTreeSet::new());
    for value in &vals {
        let of: Vec<Vec<u8>> = variants(value)
            .into_iter()
            .map(String::into_bytes)
            .collect();
        if !others.contains(value) {
            own.extend(of.iter().cloned());
        }
        forms.extend(of);
    }
    let matcher = Needles::new(forms, &own);
    let wide_forms: BTreeSet<Vec<u8>> = vals.iter().flat_map(|v| utf16_bytes(v)).collect();
    // Only ever looked for whole.
    let wide = Needles::new(wide_forms, &BTreeSet::new());
    Built {
        values: vals,
        fresh: BTreeSet::new(),
        others,
        matcher,
        wide,
    }
}

pub struct Redactor {
    inner: RwLock<Built>,
    /// Authenticator codes the browser typed: too short to mask inside other text, so only a whole run of digits
    /// equal to one is; the newest few are kept.
    codes: RwLock<Vec<String>>,
    /// The plans its turn runs on: what one of them is refreshed to is the turn's own secret (`hide_plan`).
    plans: Mutex<BTreeSet<String>>,
    /// How many times it was given something new to hide (`Merged`).
    learned: AtomicU64,
}

/// `Redactor::merged` kept between texts: a process's stderr is masked a line at a time, and a build for each line is
/// milliseconds of one core.
#[derive(Default)]
pub struct Merged(Option<(Vec<u64>, Redactor)>);

impl Merged {
    /// Every value of `all` in one redactor, built again only once one was added to `all` or learned something new.
    /// `all` only ever grows.
    pub fn of(&mut self, all: &[&Redactor]) -> &Redactor {
        // Read before the values are: one learned in between is built in at the next text at the latest.
        let learned: Vec<u64> = all
            .iter()
            .map(|r| r.learned.load(Ordering::SeqCst))
            .collect();
        if self.0.as_ref().is_some_and(|(had, _)| *had != learned) {
            self.0 = None;
        }
        &self
            .0
            .get_or_insert_with(|| (learned, Redactor::merged(all)))
            .1
    }
}

/// `data` with every whole run of digits that equals one of `codes` masked, or None when there is none.
fn mask_codes(data: &[u8], codes: &[String]) -> Option<Vec<u8>> {
    if codes.is_empty() {
        return None;
    }
    let (mut out, mut i, mut hit) = (Vec::with_capacity(data.len()), 0, false);
    while i < data.len() {
        let end = i + data[i..].iter().take_while(|b| b.is_ascii_digit()).count();
        if end == i {
            out.push(data[i]);
            i += 1;
            continue;
        }
        if codes.iter().any(|c| c.as_bytes() == &data[i..end]) {
            out.extend_from_slice(MASK.as_bytes());
            hit = true;
        } else {
            out.extend_from_slice(&data[i..end]);
        }
        i = end;
    }
    hit.then_some(out)
}

/// Keep enough lookahead to see a full match at the boundary. The visitor can consume
/// past the nominal split when a replacement spans it.
fn scan_windows(
    mut input: impl Read,
    overlap: usize,
    mut visit: impl FnMut(&[u8], usize) -> io::Result<usize>,
) -> io::Result<()> {
    let mut buf = vec![0; SCAN_CHUNK + overlap];
    let mut filled = 0;
    loop {
        let n = input.read(&mut buf[filled..])?;
        filled += n;
        if n == 0 {
            visit(&buf[..filled], filled)?;
            return Ok(());
        }
        if filled == buf.len() {
            let consumed = visit(&buf, SCAN_CHUNK)?;
            buf.copy_within(consumed..filled, 0);
            filled -= consumed;
        }
    }
}

fn holds_match(m: &Needles, data: &[u8]) -> bool {
    m.is_match(String::from_utf8_lossy(data).as_bytes())
        || (!data.is_ascii() && m.is_match(data.iter().map(|&b| b as char).collect::<String>()))
}

/// What a file holds, including the Git binary heuristic and UTF-16 forms at any offset.
fn inspect_file(input: impl Read, m: &Needles, wide: Option<&Needles>) -> io::Result<(bool, bool)> {
    let mut holds = false;
    let mut binary = false;
    let mut first = true;
    let overlap = m.longest().max(wide.map_or(0, Needles::longest)) + 3;
    scan_windows(input, overlap, |bytes, split| {
        if first {
            binary = bytes.iter().take(8000).any(|&b| b == 0)
                || bytes.starts_with(&[0xff, 0xfe])
                || bytes.starts_with(&[0xfe, 0xff]);
            first = false;
        }
        if wide.is_some_and(|w| w.is_match(bytes)) {
            binary = true;
            holds = true;
        }
        holds = holds || holds_match(m, bytes);
        Ok(split)
    })?;
    Ok((holds, binary))
}

/// Replace secrets, then mask whole digit runs. Keep at most one possible code between writes.
fn rewrite_file(
    input: impl Read,
    mut out: impl Write,
    m: &Needles,
    codes: &[String],
) -> io::Result<()> {
    let max_code = codes.iter().map(String::len).max().unwrap_or(0);
    let mut digits = Vec::new();
    let mut long_run = false;
    let mut write = |mut bytes: &[u8]| -> io::Result<()> {
        if max_code == 0 {
            return out.write_all(bytes);
        }
        while let Some(&first) = bytes.first() {
            let numeric = first.is_ascii_digit();
            let end = bytes
                .iter()
                .position(|b| b.is_ascii_digit() != numeric)
                .unwrap_or(bytes.len());
            let (span, rest) = bytes.split_at(end);
            bytes = rest;
            if numeric {
                if !long_run && digits.len() + span.len() <= max_code {
                    digits.extend_from_slice(span);
                } else {
                    out.write_all(&digits)?;
                    digits.clear();
                    long_run = true;
                    out.write_all(span)?;
                }
            } else {
                if codes.iter().any(|c| c.as_bytes() == digits) {
                    out.write_all(MASK.as_bytes())?;
                } else {
                    out.write_all(&digits)?;
                }
                digits.clear();
                long_run = false;
                out.write_all(span)?;
            }
        }
        Ok(())
    };
    scan_windows(input, m.longest(), |bytes, split| {
        let mut start = 0;
        for hit in m.find_iter(bytes).take_while(|hit| hit.start < split) {
            write(&bytes[start..hit.start])?;
            write(MASK.as_bytes())?;
            start = hit.end;
        }
        let consumed = split.max(start);
        write(&bytes[start..consumed])?;
        Ok(consumed)
    })?;
    if codes.iter().any(|c| c.as_bytes() == digits) {
        out.write_all(MASK.as_bytes())
    } else {
        out.write_all(&digits)
    }
}

/// What one scrub masks: the secrets' matcher and the codes, each optional.
struct Masks<'a> {
    matcher: Option<&'a Needles>,
    codes: &'a [String],
}

impl Masks<'_> {
    fn hit(&self, s: &str) -> bool {
        self.matcher.is_some_and(|m| m.is_match(s))
            || mask_codes(s.as_bytes(), self.codes).is_some()
    }

    /// `s` masked; called only when `hit` says it holds something.
    fn apply(&self, s: &str) -> String {
        let out = match self.matcher {
            Some(m) if m.is_match(s) => masked(m, s),
            _ => s.to_string(),
        };
        // Only ASCII digits are replaced, so the text stays UTF-8.
        match mask_codes(out.as_bytes(), self.codes) {
            Some(b) => String::from_utf8(b).unwrap_or_default(),
            None => out,
        }
    }
}

impl Redactor {
    pub fn new(secrets: &[String]) -> Redactor {
        Redactor {
            inner: RwLock::new(build(secrets)),
            codes: RwLock::new(vec![]),
            plans: Mutex::default(),
            learned: AtomicU64::new(0),
        }
    }

    /// Login values the browser typed or copied (a website password, a username) to mask from now on, any of at
    /// least `LOGIN_MIN_LENGTH` characters.
    pub fn add_login(&self, secrets: &[String]) {
        self.hide(login_values(secrets), true);
    }

    /// Login values another turn or person has, as far as this turn can tell: masked, but never waited for.
    fn add_others(&self, secrets: &[String]) {
        self.hide(login_values(secrets), false);
    }

    /// Its turn runs on these plans too.
    pub fn runs_on<'a>(&self, plans: impl IntoIterator<Item = &'a String>) {
        self.plans
            .lock()
            .unwrap()
            .extend(plans.into_iter().cloned());
    }

    /// Values already chosen, hidden from the next look at a text on. They are only noted here: one plan's refreshed
    /// sign-in reaches every running turn, several values at a time, and a build for each held up the whole runner.
    fn hide(&self, chosen: BTreeSet<String>, own: bool) {
        let mut inner = self.inner.write().unwrap();
        for value in chosen {
            if inner.values.contains(&value) || inner.fresh.contains(&value) {
                // Hidden already, and now known to be the turn's own.
                if own && inner.others.remove(&value) {
                    inner.fresh.insert(value);
                }
                continue;
            }
            if !own {
                inner.others.insert(value.clone());
            }
            inner.fresh.insert(value);
            self.learned.fetch_add(1, Ordering::SeqCst);
        }
    }

    /// The matchers, holding every value given so far.
    fn built(&self) -> RwLockReadGuard<'_, Built> {
        loop {
            let inner = self.inner.read().unwrap();
            if inner.fresh.is_empty() {
                return inner;
            }
            drop(inner);
            let mut inner = self.inner.write().unwrap();
            if !inner.fresh.is_empty() {
                // The kept values were chosen when they came (a short login value among them): not filtered again.
                let mut all = std::mem::take(&mut inner.fresh);
                all.extend(inner.values.iter().cloned());
                let others = std::mem::take(&mut inner.others);
                *inner = build_values(all, others);
            }
        }
    }

    /// Authenticator codes to mask from now on (digits only, at least six; anything else is not a code).
    pub fn add_codes(&self, codes: &[String]) {
        let mut kept = self.codes.write().unwrap();
        for c in codes
            .iter()
            .map(|c| c.trim())
            .filter(|c| c.len() >= 6 && c.bytes().all(|b| b.is_ascii_digit()))
        {
            if !kept.iter().any(|k| k == c) {
                self.learned.fetch_add(1, Ordering::SeqCst);
            }
            kept.retain(|k| k != c);
            kept.push(c.to_string());
        }
        let extra = kept.len().saturating_sub(CODES_KEPT);
        kept.drain(..extra);
    }

    pub fn is_empty(&self) -> bool {
        self.built().matcher.is_none() && self.codes.read().unwrap().is_empty()
    }

    /// The kinds of automaton the matchers are, text first (tests).
    #[cfg(test)]
    fn kinds(&self) -> Vec<Option<aho_corasick::AhoCorasickKind>> {
        let inner = self.built();
        vec![
            inner.matcher.as_ref().map(|m| m.heads.kind()),
            inner.wide.as_ref().map(|m| m.heads.kind()),
        ]
    }

    #[allow(dead_code)]
    pub fn values(&self) -> Vec<String> {
        self.built().values.clone()
    }

    /// Login values and codes used to find replaced browser fields before taking a picture.
    pub fn browser_values(&self) -> Vec<String> {
        let mut values = self.values();
        values.extend(self.codes.read().unwrap().iter().cloned());
        values
    }

    pub fn add(&self, secrets: &[String]) {
        self.hide(values(secrets), true);
    }

    /// One redactor holding every value and code of `all`: each matched against the same text, longest first, so a
    /// value that begins another's never leaves that one's rest unmasked (as scrubbing with each in turn could).
    pub fn merged(all: &[&Redactor]) -> Redactor {
        let mut values = BTreeSet::new();
        let mut codes = vec![];
        for r in all {
            values.extend(r.built().values.iter().cloned());
            codes.extend(r.codes.read().unwrap().iter().cloned());
        }
        Redactor {
            inner: RwLock::new(build_values(values, BTreeSet::new())),
            codes: RwLock::new(codes),
            plans: Mutex::default(),
            learned: AtomicU64::new(0),
        }
    }

    /// `text` with its secrets masked: borrowed, with nothing copied, when it holds none.
    pub fn scrub_text<'a>(&self, text: &'a str) -> Cow<'a, str> {
        let inner = self.built();
        let codes = self.codes.read().unwrap();
        let masks = Masks {
            matcher: inner.matcher.as_ref(),
            codes: &codes,
        };
        if masks.hit(text) {
            Cow::Owned(masks.apply(text))
        } else {
            Cow::Borrowed(text)
        }
    }

    /// How much of `data`, which stops part way through what is being said, can be masked as it stands: what comes next
    /// changes nothing in it. The rest, usually nothing, may be the start of one of the turn's own secrets. In UTF-8
    /// text it begins on a character. What every turn hides (`hide_everywhere`, codes included) is not waited for: one
    /// turn's text would stand still for another's secret.
    pub fn settled(&self, data: &[u8]) -> usize {
        let inner = self.built();
        let mut from = 0;
        while let Some(m) = &inner.matcher {
            let hit = m.find(data, from);
            // Not inside a secret found whole; at its first byte, a longer one may still be coming.
            let starts = from..hit.as_ref().map_or(data.len(), |h| h.start + 1);
            if let Some(open) = m.open(data, starts) {
                return open;
            }
            let Some(hit) = hit else { break };
            from = hit.end;
        }
        data.len()
    }

    /// Bytes scrubbed as they are: bytes that are not UTF-8 are kept, not replaced (Python's surrogateescape).
    /// A value in UTF-16 is masked as raw bytes first: a non-ASCII one is not valid UTF-8, so decoding before this
    /// (run_diagnostics' stderr lines) would replace it and leave it unmatched.
    pub fn scrub_bytes(&self, data: &[u8]) -> Vec<u8> {
        let inner = self.built();
        let data: Cow<[u8]> = match &inner.wide {
            Some(w) if w.is_match(data) => Cow::Owned(w.mask(data)),
            _ => Cow::Borrowed(data),
        };
        let out = match &inner.matcher {
            Some(m) => m.mask(&data),
            None => data.into_owned(),
        };
        mask_codes(&out, &self.codes.read().unwrap()).unwrap_or(out)
    }

    /// The same structure with every string scrubbed; keys are left as they are. Borrowed, with nothing copied, when
    /// no string in it holds a secret. Otherwise a copy in which only the strings holding one are masked.
    pub fn scrub_json<'a>(&self, v: &'a Value) -> Cow<'a, Value> {
        let inner = self.built();
        let codes = self.codes.read().unwrap();
        if inner.matcher.is_none() && codes.is_empty() {
            return Cow::Borrowed(v);
        }
        let masks = Masks {
            matcher: inner.matcher.as_ref(),
            codes: &codes,
        };
        if !json_holds(v, &masks) {
            return Cow::Borrowed(v);
        }
        let mut owned = v.clone();
        mask_in_place(&mut owned, &masks);
        Cow::Owned(owned)
    }

    /// Whether these bytes carry a secret in any of its forms (read as latin-1, like the Python check). Codes are
    /// left out: they expire in seconds, and a number in a checkout matching one is far likelier chance.
    pub fn holds(&self, data: &[u8]) -> bool {
        self.built()
            .matcher
            .as_ref()
            .is_some_and(|m| holds_match(m, data))
    }

    /// What one changed file's bytes become (redact.py file_outcome): Clean when no form of a secret is in them;
    /// LeftOut when a UTF-16 form of one is in them (wherever it is: a UTF-16 file whose first NUL comes after 8000
    /// bytes is not rewritten, criterion 9), git would treat them as binary (a NUL in the first 8000 bytes, which every
    /// UTF-16 text with ASCII in it has), they start with a UTF-16 byte order mark, are past TEXT_LIMIT, or still hold
    /// a form once masked; else the masked bytes. A file left out is not committed and is named in the reply.
    #[cfg(test)]
    pub fn file_outcome(&self, data: &[u8]) -> FileScrub {
        let inner = self.built();
        let Some(matcher) = inner.matcher.as_ref() else {
            return FileScrub::Clean;
        };
        let (holds, binary) = inspect_file(data, matcher, inner.wide.as_ref()).unwrap();
        if !holds {
            return FileScrub::Clean;
        }
        if binary || data.len() as u64 > TEXT_LIMIT {
            return FileScrub::LeftOut;
        }
        let mut masked = Vec::new();
        rewrite_file(data, &mut masked, matcher, &self.codes.read().unwrap()).unwrap();
        if inspect_file(masked.as_slice(), matcher, inner.wide.as_ref())
            .unwrap()
            .0
        {
            return FileScrub::LeftOut;
        }
        FileScrub::Masked(masked)
    }

    /// Scrub what a turn changed in the checkout at `root`: rewrite changed text files holding a secret,
    /// report binary or oversized ones, and whether a commit made since `since`, or an older unpushed one, carries one.
    pub fn scrub_tree(&self, root: &Path, since: &str) -> Tree {
        let mut result = Tree::default();
        (result.held, result.looked) = self.look(root, since);
        if !root.join(".git").exists() {
            return result;
        }
        if self.is_empty() {
            return result;
        }
        let changed = git(
            root,
            &["status", "--porcelain", "-z", "--untracked-files=all"],
        )
        .unwrap_or_default();
        for name in changed_paths(&changed) {
            let path = root.join(&name);
            match std::fs::symlink_metadata(&path) {
                Ok(m) if m.is_file() && m.len() > TEXT_LIMIT => result.too_large.push(path),
                Ok(m) if m.is_file() => match self.scrub_file(root, &name) {
                    Scrubbed::Clean => {}
                    Scrubbed::Rewritten => result.rewritten.push(path),
                    Scrubbed::LeftOut => result.left_out.push(path),
                },
                _ => {}
            }
        }
        if !since.is_empty() {
            let range = format!("{since}..HEAD");
            let mut args = vec![
                "log",
                "-p",
                "--no-ext-diff",
                "--no-textconv",
                "--format=",
                range.as_str(),
            ];
            let shared = shared_branches(root);
            args.extend(shared.iter().map(String::as_str));
            if let Some(patch) = git(root, &args) {
                result.committed = !patch.is_empty() && self.holds(&patch);
            }
        }
        result
    }

    /// The changes (`change_id`) that would go out with the next push and hold a secret, and whether that could be told.
    /// One this turn knows is remembered: the next push may be made by a turn that was not given it, or by none.
    pub(crate) fn look(&self, root: &Path, since: &str) -> (BTreeSet<String>, bool) {
        let held = held(root);
        let cut_off: Vec<Mark> = marks(root).into_iter().filter(Mark::cut_off).collect();
        if !root.join(".git").exists() || (self.is_empty() && held.is_empty() && cut_off.is_empty())
        {
            return (BTreeSet::new(), true);
        }
        // A repository with no remote yet would be read from its first commit at the end of every turn.
        let whole = since.is_empty()
            || !held.is_empty()
            || cut_off.iter().any(|mark| mark.since != since)
            || git(root, &["for-each-ref", "--count=1", "refs/remotes"])
                .is_some_and(|refs| !refs.is_empty());
        let range = if whole {
            "HEAD".to_string()
        } else {
            format!("{since}..HEAD")
        };
        let Some(changes) = unpushed(root, &range) else {
            return (BTreeSet::new(), false);
        };
        let mut found = BTreeSet::new();
        let mut looked = true;
        let mut fresh = String::new();
        for change in changes {
            let id = change_id(&change);
            if held.contains(&id) {
                found.insert(id);
            } else if self.adds(&change) || (!cut_off.is_empty() && adds_run_token(&change)) {
                fresh += &format!("{id}\n");
                found.insert(id);
            }
        }
        if !fresh.is_empty() {
            if let Err(e) = hold(root, &fresh) {
                looked = false;
                crate::util::log(&format!(
                    "Tico runner: could not remember a commit that holds a secret ({e})"
                ));
            }
        }
        (found, looked)
    }

    /// Whether a commit's change (`unpushed`) puts a secret in. One that only takes out what is already on the remote is
    /// free to go.
    fn adds(&self, change: &[u8]) -> bool {
        self.holds(&added(change))
    }
}

/// A commit's change (`unpushed`) without the lines it takes out.
fn added(change: &[u8]) -> Vec<u8> {
    let lines = change.split_inclusive(|&b| b == b'\n');
    let added: Vec<&[u8]> = lines.filter(|line| !line.starts_with(b"-")).collect();
    added.concat()
}

/// Whether a change puts in what looks like a token made for one run or refreshed since: GitHub's, a plan's sign-in. A
/// later turn is given others, so those of a turn that was cut off are known by their shape alone.
fn adds_run_token(change: &[u8]) -> bool {
    static SHAPE: OnceLock<regex::bytes::Regex> = OnceLock::new();
    SHAPE
        .get_or_init(|| {
            regex::bytes::Regex::new(
                r"\bgh[su]_[A-Za-z0-9._-]{16,}|\bsk-ant-o[ar]t\d\d-[A-Za-z0-9_-]{16,}|\bya29\.[A-Za-z0-9._-]{20,}|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
            )
            .expect("run token shape")
        })
        .is_match(&added(change))
}

/// Beside HELD, one file for each turn in each checkout: written before its harness starts, and dropped once what it
/// committed was looked through. One left behind is of a turn cut off before that. It names the credentials that turn
/// was granted by the hub's ids, never a value: only a turn granted them too can tell what the commits hold.
const UNCHECKED: &str = "tico-unchecked-";

struct Mark {
    file: PathBuf,
    run: String,
    since: String,
    granted: BTreeSet<String>,
}

impl Mark {
    fn cut_off(&self) -> bool {
        !active()
            .lock()
            .unwrap()
            .iter()
            .any(|(run, _)| *run == self.run)
    }

    /// The commits of `rev` made since and on no remote. None when git cannot say.
    fn commits(&self, root: &Path, rev: &str) -> Option<Vec<Vec<u8>>> {
        if self.since.is_empty() {
            return unpushed(root, rev);
        }
        unpushed(root, &format!("{}..{rev}", self.since))
    }
}

/// How the names of the marks for the checkout at `root` begin. They are in the repository's own git directory, so they
/// are still there when a task's worktree went and was made again.
fn marks_at(root: &Path) -> Option<(PathBuf, String)> {
    let git = crate::gitlocks::checkout_metadata(root)?.pop()?;
    let path = root.canonicalize().ok()?;
    let id = change_id(path.as_os_str().as_encoded_bytes());
    Some((git, format!("{UNCHECKED}{}-", &id[..16])))
}

fn marks(root: &Path) -> Vec<Mark> {
    let Some((git, name)) = marks_at(root) else {
        return vec![];
    };
    let Ok(files) = std::fs::read_dir(git) else {
        return vec![];
    };
    files
        .flatten()
        .filter(|file| file.file_name().to_string_lossy().starts_with(&name))
        .map(|file| {
            // One that was cut short itself says nothing: it counts for every unpushed commit.
            let said = crate::regular_file::text(file.path(), crate::regular_file::CONTENT)
                .ok()
                .and_then(|text| serde_json::from_str::<Value>(&text).ok())
                .unwrap_or_default();
            let text = |v: &Value| v.as_str().unwrap_or_default().to_string();
            Mark {
                file: file.path(),
                run: text(&said["run"]),
                since: text(&said["since"]),
                granted: said["granted"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .map(text)
                    .collect(),
            }
        })
        .collect()
}

/// Mark what turn `run` commits at `root` from now on as unchecked, on disk before this returns. The commit it starts
/// from. A mark of a turn that was cut off goes when that turn left nothing.
pub fn mark(root: &Path, run: &str, granted: &BTreeSet<String>) -> String {
    let since = head(root);
    for old in marks(root).iter().filter(|mark| mark.cut_off()) {
        let clean = git(root, &["status", "--porcelain"]).is_some_and(|said| said.is_empty());
        if clean
            && old
                .commits(root, "HEAD")
                .is_some_and(|made| made.is_empty())
        {
            let _ = std::fs::remove_file(&old.file);
        }
    }
    if let Some(at) = marks_at(root) {
        if let Err(e) = leave_mark(at, run, &since, granted) {
            crate::util::log(&format!(
                "Tico runner: could not mark a turn's commits as unchecked ({e})"
            ));
        }
    }
    since
}

fn leave_mark(
    (git, name): (PathBuf, String),
    run: &str,
    since: &str,
    granted: &BTreeSet<String>,
) -> io::Result<()> {
    let said = serde_json::json!({"run": run, "since": since, "granted": granted});
    let file = git.join(format!("{name}{}", uuid::Uuid::new_v4().simple()));
    let mut file = std::fs::File::create_new(file)?;
    file.write_all(said.to_string().as_bytes())?;
    file.sync_all()?;
    std::fs::File::open(&git)?.sync_all()
}

/// `mark` for a checkout that turn `run` made or attached after it started: every commit there that no remote has may
/// be the turn's. An empty `run` is a turn nobody could name: the next turn given the checkout looks through it.
pub fn mark_late(root: &Path, run: &str, granted: &BTreeSet<String>) -> io::Result<()> {
    if marks(root).iter().any(|mark| mark.run == run) {
        return Ok(());
    }
    leave_mark(
        marks_at(root).ok_or(io::ErrorKind::NotFound)?,
        run,
        "",
        granted,
    )
}

/// Whether a turn that was cut off may have left a secret in the files at `root`, which nobody has read since.
pub(crate) fn left_unread(root: &Path) -> bool {
    let secrets = |mark: &Mark| mark.run.is_empty() || !mark.granted.is_empty();
    marks(root).iter().any(|m| m.cut_off() && secrets(m))
}

/// Turn `run` looked through the unpushed commits at `root` (`Redactor::look`): drop its mark, and those of turns that
/// were cut off and granted nothing it was not. The marks that stay for commits nobody has checked.
pub fn checked(root: &Path, run: &str, granted: &BTreeSet<String>) -> Vec<String> {
    for mark in marks(root) {
        if mark.run == run || (mark.cut_off() && mark.granted.is_subset(granted)) {
            let _ = std::fs::remove_file(&mark.file);
        }
    }
    unchecked(root, "HEAD", &[])
}

/// The marks of turns that made commits `rev` has to push and nobody has checked. `known` turns still run and are looked
/// at by what they know.
pub(crate) fn unchecked(root: &Path, rev: &str, known: &[(String, Arc<Redactor>)]) -> Vec<String> {
    marks(root)
        .iter()
        .filter(|mark| !known.iter().any(|(run, _)| *run == mark.run))
        .filter(|mark| mark.commits(root, rev).is_none_or(|made| !made.is_empty()))
        .filter_map(|mark| mark.file.file_name())
        .map(|name| name.to_string_lossy().into_owned())
        .collect()
}

/// In a repository's git directory, for all its worktrees: the changes (`change_id`) of commits found to hold a secret.
/// A line for a commit that is gone, or that a person pushed, does nothing.
const HELD: &str = "tico-held-commits";

fn held_file(root: &Path) -> Option<PathBuf> {
    Some(crate::gitlocks::checkout_metadata(root)?.pop()?.join(HELD))
}

fn held(root: &Path) -> BTreeSet<String> {
    held_file(root)
        .and_then(|file| crate::regular_file::text(file, crate::regular_file::CONTENT).ok())
        .map(|text| text.lines().map(str::to_string).collect())
        .unwrap_or_default()
}

fn hold(root: &Path, ids: &str) -> io::Result<()> {
    use std::os::unix::fs::MetadataExt;
    let file = held_file(root).ok_or(io::ErrorKind::NotFound)?;
    let mut options = std::fs::OpenOptions::new();
    options.append(true).create(true);
    let mut file = crate::regular_file::open(&file, &mut options, crate::regular_file::CONTENT)?;
    // As regular_file::write: what an agent linked here must not receive the runner's writes.
    if file.metadata()?.nlink() != 1 {
        return Err(io::ErrorKind::InvalidData.into());
    }
    file.write_all(ids.as_bytes())?;
    file.sync_all()
}

/// What each commit of `range` that is on no remote's branch changed: only the lines it took out or put in, so that a
/// rebase leaves it the same. Of a merge, only the lines none of its parents has: what it brings in is in their own
/// commits. A wip/ copy is a backup, not published work. None when git cannot say.
fn unpushed(root: &Path, range: &str) -> Option<Vec<Vec<u8>>> {
    let log = git(
        root,
        &[
            "log",
            "-p",
            "--cc",
            "-U0",
            "--no-ext-diff",
            "--no-textconv",
            "--format=commit %H",
            range,
            "--not",
            "--exclude=*/wip/*",
            "--remotes",
        ],
    );
    let Some(log) = log else {
        return (range.ends_with("HEAD") && unborn(root)).then(Vec::new);
    };
    let mut changes: Vec<Vec<u8>> = vec![];
    // A line of a merge's hunk begins with a sign for each parent, and its "@@@" with one more than there are parents.
    let mut parents = 0;
    for line in log.split_inclusive(|&b| b == b'\n') {
        if line.starts_with(b"commit ") {
            changes.push(vec![]);
            parents = 0;
            continue;
        }
        if line.starts_with(b"@@") {
            parents = line.iter().take_while(|&&b| b == b'@').count() - 1;
            continue;
        }
        if line.starts_with(b"diff ") {
            parents = 0;
        }
        let brought = parents > 1 && !line.iter().take(parents).all(|&b| b == b'+');
        if let Some(change) = changes.last_mut() {
            if !line.starts_with(b"index ") && !brought {
                change.extend_from_slice(line);
            }
        }
    }
    Some(changes)
}

/// Whether the checked-out branch has no commit yet. A branch git cannot read is not one: it may have commits.
fn unborn(root: &Path) -> bool {
    let Some(branch) = git(root, &["symbolic-ref", "-q", "HEAD"]) else {
        return false;
    };
    let branch = String::from_utf8_lossy(&branch).trim().to_string();
    // The branches below a name that is a folder too are listed with it.
    git(root, &["for-each-ref", "--format=%(refname)", &branch])
        .is_some_and(|refs| !String::from_utf8_lossy(&refs).lines().any(|r| r == branch))
}

fn change_id(change: &[u8]) -> String {
    use sha2::Digest;
    hex::encode(sha2::Sha256::digest(change))
}

/// Why the commits of `rev` that no remote has must stay on this computer: one was found to hold a secret, or holds one
/// that a turn in `known` hides, or nobody has looked through them since a turn made them.
pub fn held_back(
    root: &Path,
    rev: &str,
    known: &[(String, Arc<Redactor>)],
) -> Option<&'static str> {
    if !unchecked(root, rev, known).is_empty() {
        return Some("what a turn committed is not checked for secrets yet");
    }
    let held = held(root);
    if held.is_empty() && known.iter().all(|(_, r)| r.is_empty()) {
        return None;
    }
    let Some(changes) = unpushed(root, rev) else {
        return Some("its unpushed commits could not be checked for secrets");
    };
    changes
        .iter()
        .any(|c| held.contains(&change_id(c)) || known.iter().any(|(_, r)| r.adds(c)))
        .then_some("an unpushed commit holds a secret")
}

/// What `since..HEAD` leaves out besides: the commits already on a remote's other branches. A turn that rebases its
/// branch onto `main`, or merges it in, brings in the base's commits; the turn made none of them, and pushing does not
/// spread them, so a value of the turn's that happens to be in one (a token whose name says it is one, a path) is no
/// committed secret. The checked-out branch's own remote copy stays in: a commit the bot pushed itself this turn is
/// still found. On a detached HEAD nothing is left out.
fn shared_branches(root: &Path) -> Vec<String> {
    let branch = git(root, &["symbolic-ref", "-q", "--short", "HEAD"])
        .map(|o| String::from_utf8_lossy(&o).trim().to_string())
        .unwrap_or_default();
    if branch.is_empty() {
        return vec![];
    }
    vec![
        "--not".into(),
        "--exclude=*/HEAD".into(),
        format!("--exclude=*/{branch}"),
        "--remotes".into(),
    ]
}

enum Scrubbed {
    Clean,
    Rewritten,
    LeftOut,
}

/// The paths `git status --porcelain -z` lists as changed and still present, relative to the checkout. Each
/// record is `XY path`; a rename or copy (`R`/`C` in either column) is followed by its source path as a field of
/// its own, which is skipped. Paths stay bytes: a name need not be UTF-8.
pub fn changed_paths(out: &[u8]) -> Vec<PathBuf> {
    use std::os::unix::ffi::OsStrExt;
    let mut paths = vec![];
    let mut fields = out.split(|&b| b == 0);
    while let Some(record) = fields.next() {
        let (Some(&x), Some(&y), Some(&b' ')) = (record.first(), record.get(1), record.get(2))
        else {
            continue;
        };
        if [x, y].iter().any(|c| *c == b'R' || *c == b'C') {
            fields.next(); // the source path
        }
        let name = &record[3..];
        if name.is_empty() || (x, y) == (b' ', b'D') || (x, y) == (b'D', b' ') {
            continue;
        }
        paths.push(PathBuf::from(std::ffi::OsStr::from_bytes(name)));
    }
    paths
}

/// An open directory: closed on drop.
struct Dir(std::os::fd::OwnedFd);

impl Dir {
    fn open_at(parent: Option<&Dir>, name: &std::ffi::CStr) -> std::io::Result<Dir> {
        use std::os::fd::{AsRawFd, FromRawFd};
        let at = parent.map_or(libc::AT_FDCWD, |d| d.0.as_raw_fd());
        let fd = unsafe {
            libc::openat(
                at,
                name.as_ptr(),
                libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            )
        };
        if fd < 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(Dir(unsafe { std::os::fd::OwnedFd::from_raw_fd(fd) }))
    }

    fn raw(&self) -> i32 {
        use std::os::fd::AsRawFd;
        self.0.as_raw_fd()
    }
}

fn cstr(bytes: &[u8]) -> std::io::Result<std::ffi::CString> {
    std::ffi::CString::new(bytes)
        .map_err(|_| std::io::Error::from(std::io::ErrorKind::InvalidInput))
}

fn stat_at(dir: &Dir, name: &std::ffi::CStr) -> std::io::Result<libc::stat> {
    let mut st: libc::stat = unsafe { std::mem::zeroed() };
    if unsafe { libc::fstatat(dir.raw(), name.as_ptr(), &mut st, libc::AT_SYMLINK_NOFOLLOW) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    Ok(st)
}

impl Redactor {
    /// Rewrite one changed file (redact.py scrub_files) with every directory on its way opened by descriptor and
    /// without following links, so a directory swapped for a symlink after git listed the file cannot send the
    /// read or the replacement outside the checkout. The file is replaced only if it is still the one read.
    fn scrub_file(&self, root: &Path, name: &Path) -> Scrubbed {
        match self.scrub_anchored(root, name) {
            Ok(done) => done,
            Err(_) => Scrubbed::LeftOut,
        }
    }

    fn scrub_anchored(&self, root: &Path, name: &Path) -> std::io::Result<Scrubbed> {
        use std::os::fd::FromRawFd;
        use std::os::unix::ffi::OsStrExt;
        let anchored = root.canonicalize()?.join(name);
        let parts: Vec<&std::ffi::OsStr> = anchored
            .components()
            .filter_map(|c| match c {
                std::path::Component::Normal(p) => Some(p),
                _ => None,
            })
            .collect();
        let Some((file, parents)) = parts.split_last() else {
            return Ok(Scrubbed::LeftOut);
        };
        if name
            .components()
            .any(|c| !matches!(c, std::path::Component::Normal(_)))
        {
            return Ok(Scrubbed::LeftOut); // `..` or an absolute name is never followed out of the checkout
        }
        let mut dir = Dir::open_at(None, c"/")?;
        for part in parents {
            dir = Dir::open_at(Some(&dir), &cstr(part.as_bytes())?)?;
        }
        let leaf = cstr(file.as_bytes())?;
        let fd = unsafe {
            libc::openat(
                dir.raw(),
                leaf.as_ptr(),
                libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
            )
        };
        if fd < 0 {
            let err = std::io::Error::last_os_error();
            // A symlink is not scrubbed through: what it points at is not the checkout's.
            if stat_at(&dir, &leaf).is_ok_and(|st| (st.st_mode & libc::S_IFMT) == libc::S_IFLNK) {
                return Ok(Scrubbed::Clean);
            }
            return Err(err);
        }
        let mut stream = unsafe { std::fs::File::from_raw_fd(fd) };
        let info = stream.metadata()?;
        if !info.is_file() {
            return Ok(Scrubbed::Clean);
        }
        if info.len() > TEXT_LIMIT {
            return Ok(Scrubbed::LeftOut);
        }
        let inner = self.built();
        let Some(matcher) = inner.matcher.as_ref() else {
            return Ok(Scrubbed::Clean);
        };
        let (holds, binary) = inspect_file(
            (&mut stream).take(TEXT_LIMIT + 1),
            matcher,
            inner.wide.as_ref(),
        )?;
        if stream.stream_position()? > TEXT_LIMIT {
            return Ok(Scrubbed::LeftOut);
        }
        if !holds {
            return Ok(Scrubbed::Clean);
        }
        if binary {
            return Ok(Scrubbed::LeftOut);
        }
        stream.rewind()?;
        use std::os::unix::fs::MetadataExt;
        let mode = (info.mode() & 0o7777) as libc::mode_t;
        let temporary = cstr(format!(".tico-scrub-{}", uuid::Uuid::new_v4().simple()).as_bytes())?;
        let fd = unsafe {
            libc::openat(
                dir.raw(),
                temporary.as_ptr(),
                libc::O_RDWR | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                mode as libc::c_uint,
            )
        };
        if fd < 0 {
            return Err(std::io::Error::last_os_error());
        }
        let written = (|| {
            let mut out = unsafe { std::fs::File::from_raw_fd(fd) };
            if unsafe { libc::fchmod(fd, mode) } != 0 {
                return Err(std::io::Error::last_os_error());
            }
            let codes = self.codes.read().unwrap();
            let mut writer = io::BufWriter::new(&mut out);
            rewrite_file(
                (&mut stream).take(TEXT_LIMIT + 1),
                &mut writer,
                matcher,
                &codes,
            )?;
            writer.flush()?;
            drop(writer);
            out.rewind()?;
            if stream.stream_position()? > TEXT_LIMIT
                || inspect_file(&mut out, matcher, inner.wide.as_ref())?.0
            {
                return Ok(Scrubbed::LeftOut);
            }
            out.sync_all()?;
            let current = stat_at(&dir, &leaf)?;
            let after = stream.metadata()?;
            if (current.st_dev as u64, current.st_ino as u64) != (info.dev(), info.ino())
                || (
                    after.len(),
                    after.modified()?,
                    after.ctime(),
                    after.ctime_nsec(),
                ) != (
                    info.len(),
                    info.modified()?,
                    info.ctime(),
                    info.ctime_nsec(),
                )
            {
                return Ok(Scrubbed::LeftOut); // replaced since it was read
            }
            if unsafe { libc::renameat(dir.raw(), temporary.as_ptr(), dir.raw(), leaf.as_ptr()) }
                != 0
            {
                return Err(std::io::Error::last_os_error());
            }
            Ok(Scrubbed::Rewritten)
        })();
        if !matches!(written, Ok(Scrubbed::Rewritten)) {
            unsafe { libc::unlinkat(dir.raw(), temporary.as_ptr(), 0) };
        }
        written
    }
}

#[cfg(test)]
#[derive(Debug, PartialEq)]
pub enum FileScrub {
    Clean,
    LeftOut,
    Masked(Vec<u8>),
}

#[derive(Default, Debug)]
pub struct Tree {
    pub rewritten: Vec<PathBuf>,
    pub left_out: Vec<PathBuf>,
    pub too_large: Vec<PathBuf>,
    pub committed: bool,
    /// The changes (`change_id`) still to be pushed that hold one, whichever turn made them.
    pub held: BTreeSet<String>,
    /// Its unpushed commits could be looked through.
    pub looked: bool,
}

/// Credentials that can turn up in git's or the hub's words whoever's they are: a URL's user part, GitHub's
/// token formats (a stateless installation token is `ghs_<app id>_<JWT>`, with dots and dashes), Authorization headers and `name=value` credential pairs (redact.py _CREDENTIAL_SHAPES).
fn credential_shapes() -> &'static [(regex::Regex, &'static str)] {
    static SHAPES: OnceLock<Vec<(regex::Regex, &'static str)>> = OnceLock::new();
    SHAPES.get_or_init(|| {
        [
            (r#"(?i)([a-z][a-z0-9+.-]*://)[^/\s@'"]+@"#, "${1}••••@"),
            (
                r"\b(?:gh[pousr]_[A-Za-z0-9._-]{16,}|github_pat_[A-Za-z0-9_]{16,})",
                "••••",
            ),
            // Google's OAuth access (`ya29.`) and refresh (`1//0`) tokens: an Antigravity plan's, should one turn up
            // in a turn's diagnostics before its turn has registered it.
            (r"(?:\bya29\.|\b1//0)[A-Za-z0-9._-]{20,}", "••••"),
            (
                r"(?i)\b((?:proxy-)?authorization\s*:\s*)(?:(?:basic|bearer|token)\s+)?\S+",
                "${1}••••",
            ),
            (
                r"(?i)\b(basic|bearer)\s+[A-Za-z0-9+/._~-]{8,}=*",
                "${1} ••••",
            ),
            (
                r"(?i)\b(password|oauth_refresh_token|access_token|token)\s*=\s*\S+",
                "${1}=••••",
            ),
        ]
        .into_iter()
        .map(|(p, r)| (regex::Regex::new(p).expect("credential shape"), r))
        .collect()
    })
}

/// `text` with every secret `m` finds masked. Called only when it finds one.
fn masked(m: &Needles, text: &str) -> String {
    // Forms are UTF-8, so one found in UTF-8 text begins and ends between characters.
    String::from_utf8(m.mask(text.as_bytes())).unwrap_or_default()
}

/// Whether a string anywhere in `v` holds a secret.
fn json_holds(v: &Value, m: &Masks) -> bool {
    match v {
        Value::String(s) => m.hit(s),
        Value::Array(items) => items.iter().any(|i| json_holds(i, m)),
        Value::Object(map) => map.values().any(|i| json_holds(i, m)),
        _ => false,
    }
}

/// Masks, in place, the strings of `v` that hold a secret; every other value is left as it is.
fn mask_in_place(v: &mut Value, m: &Masks) {
    match v {
        Value::String(s) => {
            if m.hit(s.as_str()) {
                *s = m.apply(s);
            }
        }
        Value::Array(items) => items.iter_mut().for_each(|i| mask_in_place(i, m)),
        Value::Object(map) => map.values_mut().for_each(|i| mask_in_place(i, m)),
        _ => {}
    }
}

/// `text` with `secrets`, every running turn's secrets and anything shaped like a credential masked
/// (redact.py scrub_credentials). Always on the whole text: a token cut in half no longer looks like one.
pub fn scrub_credentials(text: &str, secrets: &[String]) -> String {
    scrub_credentials_with(text, &[&Redactor::new(secrets)])
}

/// `scrub_credentials`, for secrets that `known` maskers hold already.
pub fn scrub_credentials_with(text: &str, known: &[&Redactor]) -> String {
    let mut out = scrub_every(text, known);
    for (pattern, replacement) in credential_shapes() {
        out = pattern.replace_all(&out, *replacement).into_owned();
    }
    out
}

/// The secret values in a git environment: its tokens, by name and in TICO_GITHUB_TOKENS (redact.py env_secrets).
/// Only lists them, longest first as `Redactor::values` does: the caller builds the one masker it needs.
pub fn env_secrets(env: &std::collections::BTreeMap<String, String>) -> Vec<String> {
    let mut found: Vec<String> = values(&turn_secrets(env.iter(), &[])).into_iter().collect();
    found.sort_by_key(|v| std::cmp::Reverse(v.len()));
    found
}

/// Why a git command failed, in git's words and safe to show (redact.py git_failure): the last meaningful lines
/// of its stderr without progress or advice, scrubbed whole before anything is cut, at most `limit` characters.
pub fn git_failure(stderr: &str, secrets: &[String], limit: usize) -> String {
    static NOISE: OnceLock<regex::Regex> = OnceLock::new();
    static REASON: OnceLock<regex::Regex> = OnceLock::new();
    let noise = NOISE.get_or_init(|| {
        regex::Regex::new(
            r"(?i)^(?:hint:|cloning into|remote: (?:enumerating|counting|compressing|total)|receiving objects|resolving deltas|updating files|filtering content|checking out files|you can inspect what was checked out|and retry with|warning: clone succeeded|fatal: credential helper .* told us to quit)",
        )
        .unwrap()
    });
    let reason = REASON.get_or_init(|| {
        regex::Regex::new(r"(?i)^(?:fatal:|error:|remote:|tico\b|git-lfs|batch response|smudge|.*\b(?:error|denied|not found|timed out|too long|failed)\b)").unwrap()
    });
    let mut lines: Vec<String> = vec![];
    for raw in scrub_credentials(&stderr.replace('\r', "\n"), secrets).lines() {
        let line = raw.split_whitespace().collect::<Vec<_>>().join(" ");
        if !line.is_empty() && !noise.is_match(&line) && !lines.contains(&line) {
            lines.push(line);
        }
    }
    let mut picked: Vec<&String> = lines.iter().filter(|l| reason.is_match(l)).collect();
    if picked.is_empty() {
        picked = lines.iter().collect();
    }
    let start = picked.len().saturating_sub(3);
    let text = picked[start..]
        .iter()
        .map(|l| l.chars().take(200).collect::<String>())
        .collect::<Vec<_>>()
        .join(" / ");
    if text.chars().count() <= limit {
        text
    } else {
        format!(
            "{}…",
            text.chars()
                .take(limit.saturating_sub(1))
                .collect::<String>()
                .trim_end()
        )
    }
}

/// git with the clean environment `runner_support/safe_git.py` uses: no global or system config.
pub fn git(root: &Path, args: &[&str]) -> Option<Vec<u8>> {
    let mut argv: Vec<String> = vec!["git".into()];
    argv.extend(crate::safegit::args(root));
    argv.extend(args.iter().map(|a| a.to_string()));
    let began = std::time::Instant::now();
    let ran = crate::isolation::std_command("git")
        .args(&argv[1..])
        .env_clear()
        .envs(crate::safegit::clean_environment(
            &crate::env::process_environment(),
        ))
        .stdin(std::process::Stdio::null())
        .output();
    // The scrub's git calls are in the flight file like gitrun's: a slow `status` or `log -p` names itself.
    crate::flight::git(
        &argv,
        began.elapsed().as_millis() as u64,
        ran.as_ref().ok().and_then(|o| o.status.code()),
        ran.as_ref().err().map(|_| "io"),
    );
    let out = ran.ok()?;
    out.status.success().then_some(out.stdout)
}

/// The checkout's current commit, or "" when it has none.
pub fn head(root: &Path) -> String {
    git(root, &["rev-parse", "--verify", "-q", "HEAD"])
        .map(|o| String::from_utf8_lossy(&o).trim().to_string())
        .unwrap_or_default()
}

/// The turn's redactor, or None when it holds nothing worth hiding: the granted values, any variable whose
/// name says it is a secret, and the GitHub tokens handed to the turn.
pub fn for_turn(env: &[(String, String)], vault_values: &[String]) -> Option<Arc<Redactor>> {
    let r = Redactor::new(&turn_secrets(env.iter().map(|(k, v)| (k, v)), vault_values));
    (!r.is_empty()).then(|| Arc::new(r))
}

/// The values a turn's masker hides: the vault's, and the environment's tokens, by name and in TICO_GITHUB_TOKENS.
fn turn_secrets<'a>(
    env: impl Iterator<Item = (&'a String, &'a String)>,
    vault_values: &[String],
) -> Vec<String> {
    let mut secrets: Vec<String> = vault_values.to_vec();
    for (k, v) in env {
        let upper = k.to_uppercase();
        if ["TOKEN", "SECRET", "PASSWORD", "API_KEY"]
            .iter()
            .any(|s| upper.contains(s))
        {
            secrets.push(v.clone());
        }
        if k == "TICO_GITHUB_TOKENS" {
            if let Ok(Value::Array(groups)) = serde_json::from_str::<Value>(v) {
                for g in groups {
                    if let Some(t) = g.get("token").and_then(|t| t.as_str()) {
                        secrets.push(t.to_string());
                    }
                }
            }
        }
    }
    secrets
}

#[allow(clippy::type_complexity)]
fn active() -> &'static Mutex<Vec<(String, Arc<Redactor>)>> {
    #[allow(clippy::type_complexity)]
    static ACTIVE: OnceLock<Mutex<Vec<(String, Arc<Redactor>)>>> = OnceLock::new();
    ACTIVE.get_or_init(|| Mutex::new(Vec::new()))
}

pub fn register(aid: &str, r: Arc<Redactor>) {
    // Listed before the standing values are read: a login typed in between is either standing already or added to this
    // turn by `hide_everywhere`, never missed by both.
    active().lock().unwrap().push((aid.to_string(), r.clone()));
    // A turn that starts just after the browser typed a login hides it too: the page it reads may still show it.
    let (logins, codes) = standing_values();
    if !logins.is_empty() {
        r.add_others(&logins);
    }
    if !codes.is_empty() {
        r.add_codes(&codes);
    }
}

pub fn release(aid: &str) {
    active().lock().unwrap().retain(|(a, _)| a != aid);
}

/// How long a login value the browser typed is still masked in turns that start after it (a code goes sooner).
const STANDING_LOGIN: std::time::Duration = std::time::Duration::from_secs(60 * 60);
const STANDING_CODE: std::time::Duration = std::time::Duration::from_secs(10 * 60);

/// Values the browser typed lately: `(until, is_code, value)`.
#[allow(clippy::type_complexity)]
fn standing() -> &'static Mutex<Vec<(std::time::Instant, bool, String)>> {
    #[allow(clippy::type_complexity)]
    static STANDING: OnceLock<Mutex<Vec<(std::time::Instant, bool, String)>>> = OnceLock::new();
    STANDING.get_or_init(|| Mutex::new(Vec::new()))
}

fn standing_values() -> (Vec<String>, Vec<String>) {
    let now = std::time::Instant::now();
    let mut list = standing().lock().unwrap();
    list.retain(|(until, _, _)| *until > now);
    let pick = |code: bool| {
        list.iter()
            .filter(|(_, c, _)| *c == code)
            .map(|(_, _, v)| v.clone())
            .collect()
    };
    (pick(false), pick(true))
}

/// A value the browser typed or copied on this computer (a login value, or a code when `code`): masked in every
/// running turn's output from now on, and in turns that start within the next while.
pub fn hide_everywhere(value: &str, code: bool) {
    let value = value.trim();
    if value.is_empty() {
        return;
    }
    let keep = if code { STANDING_CODE } else { STANDING_LOGIN };
    {
        let mut list = standing().lock().unwrap();
        list.retain(|(_, c, v)| !(*c == code && v == value));
        list.push((std::time::Instant::now() + keep, code, value.to_string()));
        let extra = list.len().saturating_sub(4 * CODES_KEPT);
        list.drain(..extra);
    }
    let one = [value.to_string()];
    for (_, r) in running() {
        if code {
            r.add_codes(&one);
        } else {
            r.add_others(&one);
        }
    }
}

/// What plan `plan`'s sign-in was refreshed to: masked everywhere, as `hide_everywhere` does, and the own secrets of
/// every turn that runs on the plan.
pub fn hide_plan(plan: &str, secrets: &[String]) {
    for secret in secrets {
        hide_everywhere(secret, false);
    }
    for (_, r) in running() {
        if r.plans.lock().unwrap().contains(plan) {
            r.add_login(secrets);
        }
    }
}

/// Every running turn's redactor.
pub(crate) fn running() -> Vec<(String, Arc<Redactor>)> {
    active().lock().map(|l| l.clone()).unwrap_or_default()
}

/// `release`s a turn however it ends, a panic too.
pub struct Listed(pub String);

impl Drop for Listed {
    fn drop(&mut self) {
        release(&self.0);
    }
}

/// A log line with every running turn's secrets taken out.
pub fn scrub_log(line: &str) -> String {
    scrub_every(line, &[])
}

/// `line` with what `known` maskers and every running turn's hide taken out.
fn scrub_every(line: &str, known: &[&Redactor]) -> String {
    let turns = running();
    let mut hits: Vec<(&Redactor, String)> = known
        .iter()
        .copied()
        .chain(turns.iter().map(|(_, r)| &**r))
        .filter_map(|r| match r.scrub_text(line) {
            Cow::Owned(masked) => Some((r, masked)),
            Cow::Borrowed(_) => None,
        })
        .collect();
    let Some((_, first)) = hits.first() else {
        return line.to_string();
    };
    // Maskers that mask it alike leave nothing of each other's. Otherwise one's value may begin another's: all their
    // values are matched at once (`Redactor::merged`).
    if hits.iter().all(|(_, masked)| masked == first) {
        return hits.swap_remove(0).1;
    }
    let all: Vec<&Redactor> = hits.iter().map(|(r, _)| *r).collect();
    Redactor::merged(&all).scrub_text(line).into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Three synthetic secrets as long as a turn's real ones (a JWT, a JSON token list): a few hundred characters each.
    fn long_secrets() -> Vec<String> {
        [
            "synthetic-hub-jwt.",
            "synthetic-gh-token-",
            "synthetic-sentry-",
        ]
        .iter()
        .map(|head| format!("{head}{}", "aB3_xY9-".repeat(60)))
        .collect()
    }

    #[test]
    fn listing_a_turns_secrets_builds_no_masker() {
        // A process start lists its environment's secrets and builds one masker from them (Stderr::capture_with):
        // listing them must not build one of its own, which doubled a Claude start's cost (task 4691).
        let env: std::collections::BTreeMap<String, String> = long_secrets()
            .into_iter()
            .enumerate()
            .map(|(i, v)| (format!("SYNTHETIC_{i}_TOKEN"), v))
            .collect();
        let before = BUILDS.with(|n| n.get());
        let listed = env_secrets(&env);
        assert_eq!(listed.len(), 3);
        assert_eq!(BUILDS.with(|n| n.get()) - before, 0);
        let r = Redactor::new(&listed);
        assert_eq!(BUILDS.with(|n| n.get()) - before, 1);
        assert_eq!(
            r.scrub_text(&format!("x {} y", listed[0])),
            format!("x {MASK} y")
        );
    }

    #[test]
    fn a_matcher_falls_back_to_a_noncontiguous_nfa_when_the_contiguous_one_cannot_be_built() {
        // A contiguous NFA has a smaller state limit than a noncontiguous one; past it, building fails. The matcher
        // must then be the noncontiguous NFA aho-corasick's own choice falls back to, never no matcher (review of
        // PR 5543): no matcher would let the secrets through unmasked.
        use aho_corasick::AhoCorasickKind::{ContiguousNFA, NoncontiguousNFA};
        let built = first_built(|kind| {
            if kind == ContiguousNFA {
                Err("too many states")
            } else {
                Ok(kind)
            }
        });
        assert_eq!(built, Some(NoncontiguousNFA));
        assert_eq!(first_built(|_| Err::<(), _>("nothing builds")), None);
    }

    #[test]
    fn a_token_inside_tico_github_tokens_is_listed() {
        let env = std::collections::BTreeMap::from([(
            "TICO_GITHUB_TOKENS".to_string(),
            r#"[{"owner":"acme","token":"ghs_synthetic_installation_1234"}]"#.to_string(),
        )]);
        // The whole value is listed too (its name holds TOKEN); the token on its own is what masks it in a git URL.
        let listed = env_secrets(&env);
        assert!(
            listed.contains(&"ghs_synthetic_installation_1234".to_string()),
            "{listed:?}"
        );
    }

    #[test]
    fn a_masker_over_long_secrets_is_a_contiguous_nfa_not_a_dfa() {
        // Left to choose, aho-corasick builds a DFA for under 100 patterns: about 1.5 s in a debug build for a turn's
        // 54 KB of forms, against 50 ms for a contiguous NFA, at every process start (task 4691).
        use aho_corasick::AhoCorasickKind::ContiguousNFA;
        let r = Redactor::new(&long_secrets());
        assert_eq!(r.kinds(), vec![Some(ContiguousNFA), Some(ContiguousNFA)]);
        r.add_login(&["site-password".into()]);
        assert_eq!(r.kinds(), vec![Some(ContiguousNFA), Some(ContiguousNFA)]);
    }

    /// `n` synthetic sign-in tokens of 2,000 characters that all begin alike, as one issuer's JWTs do.
    fn sign_in_tokens(n: usize) -> Vec<String> {
        (0..n)
            .map(|i| {
                format!(
                    "eyJzeW50aGV0aWMiOiJoZWFkZXIiLCJhbGciOiJub25lIn0.{i:04}{}",
                    "aB3_xY9-".repeat(244)
                )
            })
            .collect()
    }

    #[test]
    fn many_secrets_noted_at_once_are_all_hidden_after_one_build() {
        // Every Antigravity start refreshes its plan's tokens, and each was built into every running turn's masker as
        // it came: seconds in which the runner answered nothing.
        let r = Redactor::new(&["the-turns-own-secret".into()]);
        let before = BUILDS.with(|n| n.get());
        let tokens = sign_in_tokens(6);
        for token in &tokens {
            r.add_login(std::slice::from_ref(token));
        }
        r.add(&["another-granted-secret".into()]);
        r.add_login(&["pw12".into(), tokens[0].clone()]);
        assert_eq!(BUILDS.with(|n| n.get()) - before, 0, "only noted so far");
        for secret in tokens.iter().map(String::as_str).chain([
            "the-turns-own-secret",
            "another-granted-secret",
            "pw12",
        ]) {
            assert_eq!(
                r.scrub_text(&format!("x {secret} y")),
                format!("x {MASK} y")
            );
        }
        r.add_login(&tokens);
        assert!(r.holds(tokens[5].as_bytes()));
        assert_eq!(BUILDS.with(|n| n.get()) - before, 1);
        // Given to a masker that held nothing, they count at once.
        let none = Redactor::new(&[]);
        assert!(none.is_empty());
        none.add_login(&tokens[..1]);
        assert!(!none.is_empty() && none.values().contains(&tokens[0]));
    }

    #[test]
    fn a_maskers_tables_stay_small_however_long_its_secrets_are() {
        // The automaton once held every byte of every form: tens of MB for each running turn of a computer that
        // serves many plans, built anew with every token refreshed.
        let r = Redactor::new(&sign_in_tokens(20));
        let inner = r.built();
        let tables: usize = [&inner.matcher, &inner.wide]
            .iter()
            .filter_map(|m| m.as_ref())
            .map(|m| m.heads.memory_usage())
            .sum();
        assert!(tables < 200_000, "{tables} bytes");
    }

    #[test]
    fn secrets_that_begin_alike_are_each_masked_whole_and_a_near_miss_is_left() {
        let tokens = sign_in_tokens(3);
        let r = Redactor::new(&tokens[..2]);
        let near = &tokens[1][..tokens[1].len() - 1];
        assert_eq!(
            r.scrub_text(&format!("{}{} {} {near}", tokens[1], tokens[0], tokens[2])),
            format!("{MASK}{MASK} {} {near}", tokens[2])
        );
    }

    #[test]
    fn whole_secrets_are_found_exactly_as_one_automaton_over_every_byte_finds_them() {
        // Few letters and shared beginnings, so forms begin, hold and overlap one another round the `HEAD` boundary.
        let mut seed = 0x9e37_79b9_7f4a_7c15_u64;
        let mut roll = move |n: usize| {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            (seed % n as u64) as usize
        };
        for _ in 0..300 {
            let stem: Vec<u8> = (0..HEAD * 2).map(|_| b"ab"[roll(2)]).collect();
            let forms: BTreeSet<Vec<u8>> = (0..1 + roll(8))
                .map(|_| {
                    let mut form = stem[roll(4)..][..1 + roll(HEAD + 20)].to_vec();
                    form.extend((0..roll(4)).map(|_| b"abc"[roll(3)]));
                    form
                })
                .collect();
            let listed: Vec<&Vec<u8>> = forms.iter().collect();
            let mut text = vec![];
            for _ in 0..12 {
                let form = listed[roll(listed.len())];
                text.extend_from_slice(&form[..form.len() - roll(3).min(form.len())]);
                text.extend((0..roll(3)).map(|_| b"abc"[roll(3)]));
            }
            let every_byte: Vec<_> = automaton(&listed)
                .unwrap()
                .find_iter(&text)
                .map(|m| m.range())
                .collect();
            let found: Vec<_> = Needles::new(forms.clone(), &BTreeSet::new())
                .unwrap()
                .find_iter(&text)
                .collect();
            assert_eq!(found, every_byte, "{forms:?} in {text:?}");
        }
    }

    #[test]
    fn both_github_token_formats_are_masked_in_gits_words() {
        // A stateless installation token (`ghs_<app id>_<JWT>`, the default since Oct 2026) and a classic one, synthetic.
        let stateless = format!(
            "ghs_4242_eyJhbGciOiJSUzI1NiJ9.eyJpaWQiOjc3LCJub25jZSI6InN5bnRoZXRpYyJ9.{}",
            "S1g-n_aTuRe".repeat(40)
        );
        let classic = format!("ghs_{}", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8");
        let said = format!("error: {stateless} and {classic} were refused");
        let scrubbed = scrub_credentials(&said, &[]);
        assert!(!scrubbed.contains("ghs_"), "{scrubbed}");
        assert!(!scrubbed.contains("S1g-n_aTuRe"), "{scrubbed}");
        let google = format!(
            "agy: ya29.{} and 1//0{} refused",
            "a0B1-c2_D3".repeat(8),
            "Zz9_Yy8-Xx".repeat(6)
        );
        let masked = scrub_credentials(&google, &[]);
        assert!(
            !masked.contains("a0B1") && !masked.contains("Zz9_"),
            "{masked}"
        );
        let failure = git_failure(&format!("fatal: {stateless} refused"), &[], 300);
        assert!(
            !failure.contains("eyJ") && !failure.contains("S1g-n"),
            "{failure}"
        );
    }

    #[test]
    fn browser_values_include_codes_without_changing_their_text_matching() {
        let redactor = Redactor::new(&[]);
        let login: String = std::iter::repeat_n('x', LOGIN_MIN_LENGTH).collect();
        let code = format!("{:06}", 123 * 456);
        redactor.add_login(std::slice::from_ref(&login));
        redactor.add_codes(std::slice::from_ref(&code));
        let values = redactor.browser_values();
        assert!(values.contains(&login), "login values are included");
        assert!(values.contains(&code), "codes are included");
        assert!(
            redactor.scrub_text(&code).as_ref() != code,
            "a code is covered"
        );
        let longer = format!("1{code}1");
        assert!(
            redactor.scrub_text(&longer) == longer,
            "a code is still masked only as a whole number"
        );
    }

    #[test]
    fn a_secret_is_masked_in_every_form_and_short_or_common_values_are_not() {
        let r = Redactor::new(&[
            "s3cr3t-value/x".into(),
            "short".into(),
            "password".into(),
            "user:hunter2hunter2".into(),
        ]);
        let b64 = base64::engine::general_purpose::STANDARD.encode("s3cr3t-value/x");
        let text = format!(
            "a s3cr3t-value/x b {} c {} d hunter2hunter2 e short password",
            quote("s3cr3t-value/x"),
            b64
        );
        assert_eq!(
            r.scrub_text(&text),
            "a •••• b •••• c •••• d •••• e short password"
        );
        assert!(
            Redactor::new(&["aaaaaaaaaaaa".into()]).is_empty(),
            "fewer than three distinct characters"
        );
    }

    #[test]
    fn a_50_mb_file_is_scanned_and_rewritten_across_chunk_boundaries() {
        let root = std::env::temp_dir().join(format!("tico-large-scrub-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir(&root).unwrap();
        let name = Path::new("large.txt");
        let mut file = std::fs::File::create(root.join(name)).unwrap();
        let secret = "fake-testing-secret-value";
        let offset = (SCAN_CHUNK * 762 - 5) as u64;
        file.set_len(TEXT_LIMIT).unwrap();
        file.write_all(&[b'x'; 8000]).unwrap(); // Git reads this as text.
        file.seek(io::SeekFrom::Start(offset)).unwrap();
        file.write_all(secret.as_bytes()).unwrap();
        drop(file);
        let redactor = Redactor::new(&[secret.into()]);
        assert!(matches!(
            redactor.scrub_file(&root, name),
            Scrubbed::Rewritten
        ));
        let mut file = std::fs::File::open(root.join(name)).unwrap();
        file.seek(io::SeekFrom::Start(offset)).unwrap();
        let mut mark = [0; MASK.len()];
        file.read_exact(&mut mark).unwrap();
        assert_eq!(&mark, MASK.as_bytes());
        std::fs::OpenOptions::new()
            .write(true)
            .open(root.join(name))
            .unwrap()
            .set_len(TEXT_LIMIT + 1)
            .unwrap();
        assert!(matches!(
            redactor.scrub_file(&root, name),
            Scrubbed::LeftOut
        ));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_renamed_non_ascii_file_is_parsed_and_scrubbed_in_place() {
        // The source path of a rename is its own field; reading it as a record split a UTF-8 character.
        let out = "R  new.txt\0漢字.txt\0 M a b.txt\0?? 漢字2.txt\0 D gone.txt\0".as_bytes();
        let names: Vec<String> = changed_paths(out)
            .iter()
            .map(|p| p.display().to_string())
            .collect();
        assert_eq!(names, ["new.txt", "a b.txt", "漢字2.txt"]);
        assert!(changed_paths(b"R").is_empty() && changed_paths("漢".as_bytes()).is_empty());

        let root =
            std::env::temp_dir().join(format!("tico-scrub-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&root).unwrap();
        let sh = |cmd: &str| {
            assert!(Command::new("sh")
                .arg("-c")
                .arg(cmd)
                .current_dir(&root)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .output()
                .unwrap()
                .status
                .success())
        };
        sh("git init -q && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m init");
        let body = "a line that stays the same\n".repeat(20);
        std::fs::write(root.join("漢字.txt"), &body).unwrap();
        sh("git add . && git -c user.name=t -c user.email=t@t commit -q -m add && git mv 漢字.txt 新しい.txt");
        let mut text = body.into_bytes();
        text.extend(b"key=granted-secret-value \xff\n");
        std::fs::write(root.join("新しい.txt"), &text).unwrap();
        sh("git add -A");
        let status = git(&root, &["status", "--porcelain", "-z"]).unwrap();
        assert!(
            status.starts_with(b"R  "),
            "{}",
            String::from_utf8_lossy(&status)
        );
        let tree = Redactor::new(&["granted-secret-value".into()]).scrub_tree(&root, "");
        assert_eq!(tree.rewritten.len(), 1, "{tree:?}");
        let written = std::fs::read(root.join("新しい.txt")).unwrap();
        assert!(
            written.ends_with(b"key=\xe2\x80\xa2\xe2\x80\xa2\xe2\x80\xa2\xe2\x80\xa2 \xff\n"),
            "non-UTF-8 bytes kept, secret masked"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_rebase_onto_the_base_is_not_a_committed_secret_and_the_bots_own_commit_still_is() {
        let top =
            std::env::temp_dir().join(format!("tico-rebase-{}", uuid::Uuid::new_v4().simple()));
        let (origin, root) = (top.join("origin.git"), top.join("work"));
        std::fs::create_dir_all(&top).unwrap();
        let sh = |cmd: &str| {
            let out = Command::new("sh")
                .arg("-c")
                .arg(format!(
                    "git -c user.name=t -c user.email=t@t -c init.defaultBranch=main {cmd}"
                ))
                .current_dir(if root.exists() { &root } else { &top })
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_AUTHOR_NAME", "t")
                .env("GIT_AUTHOR_EMAIL", "t@t")
                .env("GIT_COMMITTER_NAME", "t")
                .env("GIT_COMMITTER_EMAIL", "t@t")
                .output()
                .unwrap();
            assert!(
                out.status.success(),
                "{cmd}: {}",
                String::from_utf8_lossy(&out.stderr)
            );
            String::from_utf8_lossy(&out.stdout).trim().to_string()
        };
        sh(&format!("init -q --bare {}", origin.display()));
        sh(&format!("clone -q {} work", origin.display()));
        sh("commit -q --allow-empty -m init");
        sh("push -q origin main");
        sh("switch -q -c tico/1234abcd-task");
        std::fs::write(root.join("task.txt"), "the task's work\n").unwrap();
        sh("add . && git -c user.name=t -c user.email=t@t commit -q -m task");
        sh("push -q origin tico/1234abcd-task");
        // Someone else's commit on main holds a value this turn treats as a secret.
        sh("switch -q main");
        std::fs::write(root.join("main.txt"), "path=granted-secret-value\n").unwrap();
        sh("add . && git -c user.name=t -c user.email=t@t commit -q -m main && git push -q origin main");
        sh("switch -q tico/1234abcd-task");
        let since = head(&root);
        let r = Redactor::new(&["granted-secret-value".into()]);
        sh("rebase -q origin/main");
        assert!(
            !r.scrub_tree(&root, &since).committed,
            "the base's commits are not this turn's"
        );
        std::fs::write(root.join("task.txt"), "key=granted-secret-value\n").unwrap();
        sh("commit -q -am leak");
        assert!(
            r.scrub_tree(&root, &since).committed,
            "the bot's own commit is found"
        );
        sh("push -q -f origin tico/1234abcd-task");
        assert!(
            r.scrub_tree(&root, &since).committed,
            "and still is once the bot pushed it itself"
        );
        sh("checkout -q --detach");
        assert!(r.scrub_tree(&root, &since).committed);
        let _ = std::fs::remove_dir_all(&top);
    }

    /// A held commit stays held for a turn that was not given its secret, rebased or not, until it no longer adds it. One
    /// that touches a secret the remote already has is held for nothing.
    #[test]
    fn a_held_commit_is_known_again_after_a_rebase_and_let_go_once_the_secret_is_out() {
        let top = std::env::temp_dir().join(format!("tico-held-{}", uuid::Uuid::new_v4().simple()));
        let root = top.join("work");
        std::fs::create_dir_all(&root).unwrap();
        let sh = |cmd: &str| {
            let out = Command::new("sh")
                .args(["-ec", cmd])
                .current_dir(&root)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_AUTHOR_NAME", "t")
                .env("GIT_AUTHOR_EMAIL", "t@t")
                .env("GIT_COMMITTER_NAME", "t")
                .env("GIT_COMMITTER_EMAIL", "t@t")
                .output()
                .unwrap();
            let said = String::from_utf8_lossy(&out.stderr).to_string();
            assert!(out.status.success(), "{cmd}: {said}");
        };
        sh("git init -q --bare -b main ../origin.git && git init -q -b main && git remote add origin ../origin.git");
        sh("printf 'a\\nkey=granted-secret-value\\nb\\n' > public.txt && git add . && git commit -qm public");
        sh("git push -q -u origin main && git fetch -q");
        let knows = Redactor::new(&["granted-secret-value".into()]);
        let other = Redactor::new(&["another-secret-value".into()]);
        let nothing = Redactor::new(&[]);
        let since = head(&root);

        sh("printf 'A\\nB\\n' > public.txt && git commit -qam 'Take the key out'");
        assert!(knows.scrub_tree(&root, &since).held.is_empty());
        assert_eq!(held_back(&root, "HEAD", &[]), None);
        sh("git push -q");

        sh("echo key=granted-secret-value > key.txt && git add . && git commit -qm leak");
        let leak = head(&root);
        assert!(
            other.scrub_tree(&root, &leak).held.is_empty(),
            "nobody has seen it"
        );
        let mid_turn = [(
            "a-running".to_string(),
            Arc::new(Redactor::new(&["granted-secret-value".into()])),
        )];
        assert!(held_back(&root, "HEAD", &mid_turn).is_some());
        let tree = knows.scrub_tree(&root, &leak);
        assert!(
            !tree.held.is_empty() && !tree.committed,
            "an earlier turn made it"
        );
        sh("git switch -q -c other origin/main && echo more > more.txt && git add . && git commit -qm more && git push -q origin other:main");
        assert_eq!(held_back(&root, "HEAD", &[]), None, "another branch");
        sh("git switch -q main && git fetch -q && git rebase -q origin/main");
        assert_ne!(head(&root), leak);
        for turn in [&other, &nothing] {
            assert_eq!(turn.scrub_tree(&root, &head(&root)).held, tree.held);
        }
        assert!(held_back(&root, "HEAD", &[]).is_some());

        sh("echo key=elsewhere > key.txt && git commit -qa --amend --no-edit");
        assert!(knows.scrub_tree(&root, &since).held.is_empty());
        assert_eq!(held_back(&root, "HEAD", &[]), None);
        let _ = std::fs::remove_dir_all(&top);
    }

    /// A secret put in while a merge was resolved is in no other commit. One that the merge brought from the remote, on
    /// lines both sides changed too, holds nothing back.
    #[test]
    fn a_secret_is_held_when_a_merge_put_it_in_and_not_when_the_remote_had_it() {
        let top =
            std::env::temp_dir().join(format!("tico-merge-{}", uuid::Uuid::new_v4().simple()));
        let root = top.join("work");
        std::fs::create_dir_all(&root).unwrap();
        let sh = |cmd: &str| {
            let done = Command::new("sh")
                .args(["-ec", cmd])
                .current_dir(&root)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .envs(["AUTHOR", "COMMITTER"].map(|who| (format!("GIT_{who}_NAME"), "t")))
                .envs(["AUTHOR", "COMMITTER"].map(|who| (format!("GIT_{who}_EMAIL"), "t@t")))
                .status();
            assert!(done.unwrap().success(), "{cmd}");
        };
        sh("git init -q --bare -b main ../origin.git && git init -q -b main && git remote add origin ../origin.git");
        sh("printf 'a\\nb\\nc\\n' > a.txt && git add . && git commit -qm a && git push -q -u origin main");
        sh("printf 'a\\nkey=granted-secret-value\\nc\\n' > a.txt && git commit -qam theirs && git push -q");
        let since = head(&root);
        sh("git reset -q --hard HEAD~1 && printf 'a\\nours\\nc\\n' > a.txt && git commit -qam ours");
        sh("git merge -q origin/main || printf 'a\\nours\\nkey=granted-secret-value\\nc\\n' > a.txt");
        sh("git commit -qam merge && git rev-parse -q --verify HEAD^2");
        let knows = Redactor::new(&["granted-secret-value".into()]);
        assert!(knows.scrub_tree(&root, &since).held.is_empty());
        assert_eq!(held_back(&root, "HEAD", &[]), None);

        sh("printf 'a\\nours\\nkey=granted-secret-value\\nagain=granted-secret-value\\nc\\n' > a.txt");
        sh("git commit -qa --amend --no-edit");
        assert!(!knows.scrub_tree(&root, &since).held.is_empty());
        assert!(held_back(&root, "HEAD", &[]).is_some());

        // A commit found before the merge is known again after it.
        sh("git reset -q --hard HEAD^1 && echo key=granted-secret-value > key.txt && git add . && git commit -qm leak");
        assert!(!knows.scrub_tree(&root, &since).held.is_empty());
        sh("git merge -q origin/main || printf 'a\\nboth\\nc\\n' > a.txt");
        sh("git commit -qam merge");
        assert!(held_back(&root, "HEAD", &[]).is_some());
        let _ = std::fs::remove_dir_all(&top);
    }

    /// A repository with no commits yet has nothing to hold back. One git cannot read may have.
    #[test]
    fn a_repository_with_no_commits_holds_nothing_and_one_that_cannot_be_read_does() {
        let root = std::env::temp_dir().join(format!("tico-new-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&root).unwrap();
        let sh = |cmd: &str| {
            let done = Command::new("sh")
                .args(["-ec", cmd])
                .current_dir(&root)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .envs(["AUTHOR", "COMMITTER"].map(|who| (format!("GIT_{who}_NAME"), "t")))
                .envs(["AUTHOR", "COMMITTER"].map(|who| (format!("GIT_{who}_EMAIL"), "t@t")))
                .status();
            assert!(done.unwrap().success(), "{cmd}");
        };
        let knows = Redactor::new(&["granted-secret-value".into()]);
        let nobody = BTreeSet::new();
        sh("git init -q -b main && echo draft > a.txt");
        mark(
            &root,
            "a-cut-off",
            &BTreeSet::from(["cred-acme".to_string()]),
        );
        let since = mark(&root, "a-first", &nobody);
        let tree = knows.scrub_tree(&root, &since);
        assert!(tree.looked && tree.held.is_empty());
        assert!(checked(&root, "a-first", &nobody).is_empty());
        assert_eq!(held_back(&root, "HEAD", &[]), None);

        // The first commit is looked through as any other.
        sh("echo key=granted-secret-value > key.txt && git add . && git commit -qm first");
        assert_eq!(knows.scrub_tree(&root, "").held.len(), 1);

        for broken in ["not a commit", "1111111111111111111111111111111111111111"] {
            std::fs::write(root.join(".git/refs/heads/main"), broken).unwrap();
            assert!(!knows.scrub_tree(&root, "").looked, "{broken}");
            assert!(held_back(&root, "HEAD", &[]).is_some(), "{broken}");
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    /// A repository with no remote yet is looked through from where the turn that was cut off began. That turn's own
    /// short-lived token is known by its shape, and a turn that left nothing holds nothing back.
    #[test]
    fn a_turn_cut_off_in_a_repository_with_no_remote_is_looked_through_by_the_next() {
        let root = std::env::temp_dir().join(format!("tico-cut-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&root).unwrap();
        let sh = |cmd: &str| {
            let done = Command::new("sh")
                .args(["-ec", cmd])
                .current_dir(&root)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .envs(["AUTHOR", "COMMITTER"].map(|who| (format!("GIT_{who}_NAME"), "t")))
                .envs(["AUTHOR", "COMMITTER"].map(|who| (format!("GIT_{who}_EMAIL"), "t@t")))
                .status();
            assert!(done.unwrap().success(), "{cmd}");
        };
        sh("git init -q -b main && echo a > a.txt && git add . && git commit -qm a");
        let granted = BTreeSet::from(["cred-acme".to_string()]);
        let knows = Redactor::new(&["granted-secret-value".into()]);
        let nothing = Redactor::new(&[]);
        let next = |turn: &Redactor, granted: &BTreeSet<String>| {
            let since = mark(&root, "a-next", granted);
            let tree = turn.scrub_tree(&root, &since);
            assert!(tree.looked);
            (
                !tree.held.is_empty(),
                !checked(&root, "a-next", granted).is_empty(),
            )
        };
        mark(&root, "a-idle", &granted);
        assert_eq!(held_back(&root, "HEAD", &[]), None, "it left nothing");
        assert_eq!(next(&nothing, &BTreeSet::new()), (false, false));
        assert!(marks(&root).is_empty());

        mark(&root, "a-cut-off", &granted);
        sh("echo key=granted-secret-value > key.txt && git add . && git commit -qm key");
        assert_eq!(next(&nothing, &BTreeSet::new()), (false, true));
        assert!(held_back(&root, "HEAD", &[]).is_some());
        assert_eq!(next(&knows, &granted), (true, false));
        assert!(held_back(&root, "HEAD", &[]).is_some());
        sh("echo none > key.txt && git commit -qa --amend --no-edit");
        assert_eq!(held_back(&root, "HEAD", &[]), None);

        mark(&root, "a-cut-off-too", &BTreeSet::new());
        let token = format!("ghs_{}", "synthetic".repeat(3));
        sh(&format!(
            "echo {token} > token.txt && git add . && git commit -qm token"
        ));
        assert_eq!(next(&nothing, &BTreeSet::new()), (true, false));
        assert!(held_back(&root, "HEAD", &[]).is_some());
        let _ = std::fs::remove_dir_all(&root);
    }

    /// A UTF-16 file with no byte order mark whose first NUL comes after git's 8000-byte binary window (text in a script
    /// whose UTF-16 units have no zero byte, then the secret): left out and named, never rewritten (criterion 9, Review
    /// on c4b9a23). `left_out` is what the reply names: "left out of the commit: <name> (contains a secret)".
    #[test]
    fn a_utf16_file_whose_first_nul_is_late_is_left_out_in_both_byte_orders() {
        let secret = "granted-wide-secret-value";
        let r = Redactor::new(&[secret.to_string()]);
        let text = format!("{}{secret}\n", "漢字".repeat(2100));
        let le: Vec<u8> = text.encode_utf16().flat_map(|u| u.to_le_bytes()).collect();
        let be: Vec<u8> = text.encode_utf16().flat_map(|u| u.to_be_bytes()).collect();
        for data in [&le, &be] {
            assert!(!data.iter().take(8000).any(|&b| b == 0) && !data.starts_with(&[0xff, 0xfe]));
            assert!(
                matches!(r.file_outcome(data), FileScrub::LeftOut),
                "{:?}",
                r.file_outcome(data)
            );
        }
        let root =
            std::env::temp_dir().join(format!("tico-scrub-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir_all(&root).unwrap();
        assert!(Command::new("sh")
            .arg("-c")
            .arg("git init -q && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m init")
            .current_dir(&root)
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .output()
            .unwrap()
            .status
            .success());
        std::fs::write(root.join("notes-le.txt"), &le).unwrap();
        std::fs::write(root.join("notes-be.txt"), &be).unwrap();
        let tree = r.scrub_tree(&root, "");
        let mut named: Vec<String> = tree
            .left_out
            .iter()
            .map(|p| p.file_name().unwrap().to_string_lossy().into_owned())
            .collect();
        named.sort();
        assert_eq!(named, ["notes-be.txt", "notes-le.txt"], "{tree:?}");
        assert!(tree.rewritten.is_empty(), "{tree:?}");
        assert_eq!(
            std::fs::read(root.join("notes-le.txt")).unwrap(),
            le,
            "left as it was"
        );
        assert_eq!(
            std::fs::read(root.join("notes-be.txt")).unwrap(),
            be,
            "left as it was"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// A non-ASCII secret in UTF-16 is not valid UTF-8: bytes are masked before anything decodes them.
    #[test]
    fn a_non_ascii_secret_in_utf16_bytes_is_masked_before_decoding() {
        let secret = "granted-wïde-sécret";
        let r = Redactor::new(&[secret.to_string()]);
        for wide in utf16_bytes(secret) {
            let mut line = b"failed: ".to_vec();
            line.extend(&wide);
            let out = r.scrub_bytes(&line);
            assert_eq!(out, [b"failed: ".as_slice(), MASK.as_bytes()].concat());
        }
    }

    /// Cases A-E (spec E-607), from the file runner_support/tests/test_redact.py reads too, so both scrubs agree.
    #[test]
    fn each_shared_encoded_case_is_masked_or_left_out_and_logs_show_the_mark() {
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let doc: Value = serde_json::from_str(
            &std::fs::read_to_string(
                repo.join("runner_support/tests/fixtures/redact_encoded_cases.json"),
            )
            .unwrap(),
        )
        .unwrap();
        let r = Redactor::new(&[doc["secret"].as_str().unwrap().to_string()]);
        for case in doc["files"].as_array().unwrap() {
            let hex = case["hex"].as_str().unwrap();
            let data: Vec<u8> = (0..hex.len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
                .collect();
            let id = case["id"].as_str().unwrap();
            match (r.file_outcome(&data), case["expect"].as_str().unwrap()) {
                (FileScrub::Clean, "clean") | (FileScrub::LeftOut, "left_out") => {}
                (FileScrub::Masked(out), "masked") => assert_eq!(
                    String::from_utf8(out).unwrap(),
                    case["masked"].as_str().unwrap(),
                    "{id}"
                ),
                (got, want) => panic!("{id}: {got:?}, want {want}"),
            }
        }
        for case in doc["logs"].as_array().unwrap() {
            assert_eq!(
                r.scrub_text(case["line"].as_str().unwrap()),
                case["masked"].as_str().unwrap(),
                "{}",
                case["id"]
            );
        }
    }

    #[test]
    fn the_python_redactor_agrees() {
        let secrets = [
            "granted-file-secret-fixture",
            "Zm9vYmFyYmF6cXV4",
            "a:b c+d/e=fghij",
        ];
        let sample = "x granted-file-secret-fixture y Z3JhbnRlZC1maWxlLXNlY3JldC1maXh0dXJl z a%3Ab%20c%2Bd%2Fe%3Dfghij w b c+d/e=fghij";
        let r = Redactor::new(&secrets.iter().map(|s| s.to_string()).collect::<Vec<_>>());
        let script = "import sys,json\nsys.path.insert(0,sys.argv[1])\nfrom runner_support.redact import Redactor\nprint(Redactor(json.loads(sys.argv[2])).scrub_text(sys.argv[3]))";
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let out = Command::new("python3")
            .args(["-c", script])
            .arg(repo)
            .arg(serde_json::to_string(&secrets).unwrap())
            .arg(sample)
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert_eq!(
            r.scrub_text(sample),
            String::from_utf8_lossy(&out.stdout).trim_end_matches('\n')
        );
    }

    #[test]
    fn a_secret_inside_a_nested_string_is_masked_and_a_value_without_one_comes_back_as_it_was() {
        use serde_json::json;
        let r = Redactor::new(&["granted-secret-value".into()]);
        let nested = json!({"kind": "tool", "input": {"argv": ["git", "clone", "https://x/granted-secret-value"], "env": {"NOTE": "fine"}}});
        let clean = r.scrub_json(&nested);
        assert_eq!(clean["input"]["argv"][2], "https://x/••••");
        assert_eq!(clean["kind"], "tool");
        assert_eq!(clean["input"]["argv"][1], "clone");
        assert_eq!(clean["input"]["env"]["NOTE"], "fine");
        let plain =
            json!({"kind": "delta", "text": "no secret here", "n": 3, "list": [null, true]});
        let untouched = r.scrub_json(&plain);
        assert!(
            matches!(untouched, Cow::Borrowed(_)),
            "a value with no secret is borrowed, not copied"
        );
        assert_eq!(*untouched, plain);
        assert!(matches!(r.scrub_text("no secret here"), Cow::Borrowed(_)));
    }

    #[test]
    fn a_typed_code_is_masked_as_a_whole_number_only() {
        let r = Redactor::new(&[]);
        r.add_codes(&["287082".into(), "abc123".into(), "12345".into()]);
        assert!(!r.is_empty());
        assert_eq!(
            r.scrub_text("value=287082, 2870821 a287082b \"287082\""),
            "value=••••, 2870821 a••••b \"••••\""
        );
        assert_eq!(
            r.scrub_text("abc123 12345"),
            "abc123 12345",
            "not codes, never masked"
        );
        assert!(matches!(r.scrub_text("no code 12"), Cow::Borrowed(_)));
        assert_eq!(
            r.scrub_bytes(b"\xff287082"),
            b"\xff\xe2\x80\xa2\xe2\x80\xa2\xe2\x80\xa2\xe2\x80\xa2"
        );
        assert_eq!(
            r.scrub_json(&serde_json::json!({"out": ["287082"]}))["out"][0],
            MASK
        );
        assert!(!r.holds(b"287082"), "a checkout is not searched for codes");
        for n in 0..CODES_KEPT as u32 {
            r.add_codes(&[format!("{:06}", 900000 + n)]);
        }
        assert_eq!(
            r.scrub_text("287082 900001"),
            "287082 ••••",
            "the oldest code goes first"
        );
        let turn = Arc::new(Redactor::new(&[]));
        register("a-code-turn", turn.clone());
        turn.add_codes(&["135790".into()]);
        assert_eq!(scrub_log("code 135790"), "code ••••");
        release("a-code-turn");
    }

    #[test]
    fn text_that_stops_part_way_is_settled_up_to_where_a_secret_may_have_begun() {
        let r = Redactor::new(&[
            "granted-value".into(),
            "granted-value-and-more".into(),
            "value-tail-é-end".into(),
            "tail-and-tail".into(),
        ]);
        let settled = |text: &str| text[..r.settled(text.as_bytes())].to_string();
        for whole in ["", "The plan is ready.", "a granted sea", "granted-valve"] {
            assert_eq!(settled(whole), whole);
        }
        assert_eq!(settled("a long g"), "a long ");
        assert_eq!(settled("key granted-val"), "key ");
        // Whole, yet the start of a longer one.
        assert_eq!(settled("key granted-value"), "key ");
        assert_eq!(settled("key granted-value now"), "key granted-value now");
        // Its end begins another, which is no start of one: the first is taken whole.
        assert_eq!(settled("granted-value-tail-é"), "granted-value-tail-é");
        assert_eq!(settled("a tail-and-tail"), "a tail-and-tail");
        assert_eq!(settled("a value-tail-é"), "a ");
        // The forms a value is written in count too.
        assert_eq!(settled("a value-tail-%C3"), "a ");
    }

    #[test]
    fn only_a_turns_own_secret_makes_its_text_wait() {
        let turn = Arc::new(Redactor::new(&["granted-value".into()]));
        turn.runs_on(&["acme-plan".to_string()]);
        register("a-turn-beside-others", turn.clone());
        hide_everywhere("typed-for-another", false);
        hide_everywhere("864209", true);
        hide_plan("another-plan", &["refreshed-for-another".into()]);
        hide_plan("acme-plan", &["refreshed-for-acme".into()]);
        let later = Arc::new(Redactor::new(&["later-value".into()]));
        register("a-later-turn-beside-others", later.clone());
        release("a-turn-beside-others");
        release("a-later-turn-beside-others");

        let settled = |r: &Redactor, text: &str| text[..r.settled(text.as_bytes())].to_string();
        for r in [&turn, &later] {
            for whole in [
                "it was typed-for-an",
                "code 8642",
                "code 864209",
                "refreshed-for-an",
            ] {
                assert_eq!(settled(r, whole), whole);
            }
            assert_eq!(
                r.scrub_text("typed-for-another 864209 refreshed-for-another refreshed-for-acme"),
                "•••• •••• •••• ••••"
            );
        }
        assert_eq!(settled(&turn, "it is granted-v"), "it is ");
        assert_eq!(settled(&turn, "it is refreshed-for-ac"), "it is ");
        assert_eq!(settled(&later, "refreshed-for-ac"), "refreshed-for-ac");
        // Hidden for another turn first, then granted to this one.
        later.add(&["typed-for-another".into()]);
        assert_eq!(settled(&later, "it was typed-for-an"), "it was ");
    }

    #[test]
    fn a_text_that_ends_in_a_space_never_waits() {
        // A sign-in file is one of its turn's secrets, and what follows its first colon is hidden by itself.
        let file =
            r#"{"auth_mode": "chatgpt", "tokens": {"access_token": "synthetic-token-of-acme"}}"#;
        let r = Redactor::new(&[file.into(), "acme: a-value-of-acme".into()]);
        for text in ["The plan is ready. ", " "] {
            assert_eq!(r.settled(text.as_bytes()), text.len(), "{text:?}");
        }
        assert_eq!(r.scrub_text("it is a-value-of-acme."), "it is ••••.");
        assert_eq!(r.scrub_text(file), MASK);
    }

    #[test]
    fn a_keys_lines_are_masked_one_by_one_and_a_files_ordinary_lines_are_not() {
        let lines = [
            "MIIEsyntheticKeyLine0123456789abcdefghijklmnopqrstuvwxyzABCDEFGH",
            "Zm9v/synthetic+Line2/0123456789abcdefghijklmnopqrstuvwxyzABCDEFG",
            "shortLastLine0123456789==",
        ];
        let body = lines.join("\n");
        let key = format!("-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\n");
        let file = serde_json::to_string_pretty(&serde_json::json!({
            "type": "service_account",
            "token_uri": "https://oauth2.example.com/token",
            "private_key": key,
        }))
        .unwrap();
        // As a variable holds it, with its breaks written out, and inside a JSON key file.
        for value in [key.clone(), key.replace('\n', "\\n"), file.clone()] {
            let r = Redactor::new(&[value]);
            let shown = [
                r.scrub_text(&key.replace('\n', "\n    ")).into_owned(),
                r.scrub_text(&key.replace('\n', "\r\n")).into_owned(),
                lines.map(|l| r.scrub_text(l).into_owned()).join("\n"),
            ];
            for text in shown {
                assert!(!lines.iter().any(|l| text.contains(&l[..12])), "{text}");
            }
            let ordinary = "\"type\": \"service_account\", \"token_uri\": \"https://oauth2.example.com/token\"";
            assert_eq!(r.scrub_text(ordinary), ordinary);
        }
        let plain = Redactor::new(&["first line of prose\nproduction-us-east-1\n".into()]);
        assert_eq!(
            plain.scrub_text("production-us-east-1"),
            "production-us-east-1"
        );
    }

    #[test]
    fn a_short_login_value_is_masked_and_other_short_secrets_are_not() {
        let r = Redactor::new(&["granted-secret-value".into(), "pw12".into()]);
        assert_eq!(
            r.scrub_text("pw12 x"),
            "pw12 x",
            "a short vault value is not masked"
        );
        r.add_login(&["pw12".into(), "abc".into(), " ".into()]);
        assert_eq!(
            r.scrub_text("pw12 granted-secret-value abc"),
            "•••• •••• abc",
            "a login value of four or more is, three is not"
        );
        // Adding more keeps the short one: the kept values are not filtered again.
        r.add(&["another-granted-value".into()]);
        assert_eq!(r.scrub_text("pw12 another-granted-value"), "•••• ••••");

        // A turn running now, and one that starts after the browser typed it, both hide it.
        let now = Arc::new(Redactor::new(&["a-running-turn-secret".into()]));
        register("a-browser-turn", now.clone());
        hide_everywhere("Zq9!", false);
        hide_everywhere("246813", true);
        assert_eq!(now.scrub_text("Zq9! 246813"), "•••• ••••");
        let later = Arc::new(Redactor::new(&["a-later-turn-secret".into()]));
        register("a-later-browser-turn", later.clone());
        assert_eq!(
            later.scrub_text("pass Zq9! code 246813"),
            "pass •••• code ••••"
        );
        release("a-browser-turn");
        release("a-later-browser-turn");
        // Only its own: another test may be waiting for a turn to start with what it hid.
        standing()
            .lock()
            .unwrap()
            .retain(|(_, _, value)| value != "Zq9!" && value != "246813");
    }

    #[test]
    fn a_value_of_one_turn_that_begins_anothers_leaves_none_of_it_in_a_log_line() {
        let short = "log-turns-shared-start";
        let long = format!("{short}-and-a-private-rest");
        register(
            "a-short-value-turn",
            Arc::new(Redactor::new(&[short.into()])),
        );
        register(
            "a-long-value-turn",
            Arc::new(Redactor::new(&[long.clone()])),
        );
        let line = scrub_log(&format!("push with {long} and {short} failed"));
        release("a-short-value-turn");
        release("a-long-value-turn");
        assert_eq!(line, "push with •••• and •••• failed");
    }

    #[test]
    fn a_callers_own_secret_that_begins_a_running_turns_leaves_none_of_it() {
        let own = "own-token-shared-start";
        let long = format!("{own}-and-a-private-rest");
        register(
            "a-turn-behind-an-own-token",
            Arc::new(Redactor::new(&[long.clone()])),
        );
        let said = format!("push with {long} and {own} failed");
        let shown = [
            scrub_credentials(&said, &[own.to_string()]),
            crate::run_diagnostics::safe(&said, &Redactor::new(&[own.to_string()])),
        ];
        release("a-turn-behind-an-own-token");
        assert_eq!(shown, ["push with •••• and •••• failed"; 2]);
    }

    #[test]
    fn a_value_hidden_everywhere_reaches_every_redactor_a_turn_registered() {
        let first = Arc::new(Redactor::new(&["a-first-redactor-secret".into()]));
        let second = Arc::new(Redactor::new(&["a-second-redactor-secret".into()]));
        register("a-turn-registered-twice", first.clone());
        register("a-turn-registered-twice", second.clone());
        hide_everywhere("a-login-typed-mid-turn", false);
        release("a-turn-registered-twice");
        for r in [first, second] {
            assert_eq!(r.scrub_text("a-login-typed-mid-turn"), MASK);
        }
    }
}
