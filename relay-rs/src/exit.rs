//! Browser exits: a bot's browser reaches the web from another Tico computer, one its owner shares (docs/computers.md,
//! "Share internet with bots"). Python decides which bot may use which exit and mints each tunnel; this module keeps
//! the live state, pairs the bot computer's socket with the exit computer's, moves their opaque bytes (TLS end to end)
//! and counts them against the exit's daily cap.
//!
//! Two generations fence Python's reads, both durable in Python's database: an exit's policy generation (its sharing,
//! bots and cap) and a bot's selection generation (its chosen exit and the computer it runs on). A grant read before
//! either changed is refused (`exit_stale`), and a newer one closes the tunnels opened under the older.
//!
//! Three sockets, all dialled out by runners:
//! - `/api/v2/runners/me/browser-exit/ws`: the exit computer's link, held while its owner shares. Its runner token is
//!   checked by Python. The relay sends one JSON `open` message per tunnel down it. `seen` (plain GET, same check)
//!   answers the address a request came from.
//! - `/api/v2/runners/me/browser-exit/tunnels/{id}/ws?ticket=`: the bot computer's end of one tunnel. The ticket is
//!   the one-use ticket Python's grant returned to that runner.
//! - `/api/v2/runners/me/browser-exit/tunnels/{id}/exit?ticket=`: the exit computer's end, with the ticket from `open`.
//!
//! The exit's first message on its end is a text status (`{"ok":true}`, or `{"ok":false,"error":...}` when it refused
//! the address); after that only binary frames carry bytes, both ways.
use super::{close_socket, error, id, App, Close, Error, WRITE};
use axum::{
    extract::{
        ws::{Message, WebSocket, WebSocketUpgrade},
        Path, Query, State,
    },
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
};
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashMap},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use subtle::ConstantTimeEq;
use tokio::sync::{mpsc, oneshot, watch};

/// How long both ends of a granted tunnel have to connect.
const ANSWER: Duration = Duration::from_secs(15);
/// A tunnel's longest life; the browser opens a new one after.
const TUNNEL_SESSION: Duration = Duration::from_secs(3600);
/// A browser that stops reading (a paused video) holds a tunnel's writes this long before it is cut.
const TUNNEL_WRITE: Duration = Duration::from_secs(60);
const LINK_PING: Duration = Duration::from_secs(20);
const TUNNELS: usize = 4096;
const TUNNELS_PER_EXIT: usize = 256;
/// Usage rows waiting for Python; past this no new tunnel opens, so no byte goes uncounted.
const USAGE_ROWS: usize = 16384;
pub(super) const FRAME: usize = 1 << 20;
pub(super) const REPORT_BATCH: usize = 256;
/// Rows per usage batch: a full backlog (USAGE_ROWS) goes in 8 heartbeats, so a stopping Python collects it in well
/// under its drain deadline.
const BATCH_ROWS: usize = 2048;

/// What an exit computer's owner allows: Python's durable choice, with the generation that fences older grants.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
pub(super) struct Policy {
    pub generation: u64,
    pub sharing: bool,
    pub bots: Vec<String>,
    pub cap: u64,
}

impl Policy {
    fn allows(&self, bot: &str) -> bool {
        self.sharing && self.bots.iter().any(|b| b == bot)
    }
}

/// Bytes moved and tunnels closed for one exit, bot computer, bot and hostname on one UTC day, since the last batch:
/// a row of Python's per-day log, which adds it up.
#[derive(Clone, Debug, Serialize, PartialEq)]
pub(super) struct UsageRow {
    pub exit: String,
    pub runner_id: String,
    pub bot: String,
    pub host: String,
    pub day: String,
    pub bytes: u64,
    pub tunnels: u64,
}

/// Usage rows sent in every heartbeat until Python acknowledges the id; Python records an id once.
#[derive(Clone, Debug, Serialize)]
pub(super) struct UsageBatch {
    pub id: String,
    /// One more than the last batch's, within this relay's boot: Python records a batch only above the highest it has
    /// recorded for the boot, so a batch resent after any outage is never counted twice.
    pub seq: u64,
    pub rows: Vec<UsageRow>,
}

/// exit, bot computer, bot, host, day.
type UsageKey = (String, String, String, String, String);

/// The UTC date of `unix_days` days after 1970-01-01, as YYYY-MM-DD (the civil-from-days algorithm).
pub(super) fn civil_date(unix_days: i64) -> String {
    let z = unix_days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!("{year:04}-{month:02}-{day:02}")
}

/// The relay's UTC day, as days since 1970-01-01.
fn utc_day() -> u32 {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs());
    (secs / 86_400) as u32
}

#[cfg(test)]
fn utc_today() -> String {
    civil_date(i64::from(utc_day()))
}

/// The day number of a YYYY-MM-DD date: `civil_date` the other way, for the test day override.
#[cfg(test)]
fn days_from_civil(date: &str) -> u32 {
    let mut parts = date.split('-').map(|p| p.parse::<i64>().unwrap());
    let (year, month, day) = (
        parts.next().unwrap(),
        parts.next().unwrap(),
        parts.next().unwrap(),
    );
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let yoe = year - era * 400;
    let mp = (month + 9) % 12;
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    (era * 146_097 + doe - 719_468) as u32
}

struct Link {
    serial: u64,
    open: mpsc::UnboundedSender<String>,
    cancel: watch::Sender<Option<Close>>,
}

struct Tunnel {
    exit: String,
    bot: String,
    bot_generation: u64,
    /// The tunnel's slot in `Exits::rows`, where its bytes are counted.
    usage: Option<u32>,
    redemption: Option<Redemption>,
    client_ticket: Option<String>,
    exit_ticket: Option<String>,
    client: Option<oneshot::Sender<WebSocket>>,
    exit_side: Option<oneshot::Sender<WebSocket>>,
    cancel: watch::Sender<Option<Close>>,
}

/// What one tunnel has counted in its slot. `spend` adds to it by index; `flush` moves the counts into the day's
/// totals under the key they belong to.
#[derive(Default)]
struct TunnelUsage {
    /// Set while the tunnel is open. A closed tunnel keeps its slot until its task releases it, so a frame that
    /// still arrives is refused rather than counted into a slot another tunnel has taken.
    open: bool,
    /// Something was counted since the last flush. A zero-byte frame still counts its key, as it always did.
    dirty: bool,
    exit: String,
    /// The exit's number in `Budgets`: where its day budget and policy are.
    exit_no: u32,
    runner_id: String,
    bot: String,
    host: String,
    /// The UTC day the counts belong to, as days since 1970-01-01.
    day: u32,
    bytes: u64,
    tunnels: u64,
}

/// Each exit the relay has seen, numbered in the order it first appeared. A number is an index: a frame reads its
/// exit's day budget and policy from arrays by it, with no hash lookup.
#[derive(Default)]
struct Budgets {
    numbers: HashMap<String, u32>,
    /// Per exit: the UTC day its budget counts, as days since 1970-01-01 (`u32::MAX` before its first byte).
    days: Vec<u32>,
    /// Per exit: that same day as YYYY-MM-DD, and the bytes counted on it. Kept across a Python restart: a fresh
    /// relay starts each exit from the bytes Python has recorded.
    counted: Vec<(String, u64)>,
}

#[cfg(test)]
impl std::ops::Index<&str> for Budgets {
    type Output = (String, u64);

    fn index(&self, exit: &str) -> &(String, u64) {
        &self.counted[self.numbers[exit] as usize]
    }
}

#[derive(Default)]
pub(super) struct Exits {
    budgets: Budgets,
    /// Per exit number: the policy Python pushed. Its cap is read on every frame.
    policies: Vec<Option<Policy>>,
    links: HashMap<String, Link>,
    model_links: HashMap<String, Link>,
    model_generations: HashMap<String, u64>,
    model_owners: HashMap<String, usize>,
    tunnels: HashMap<String, Tunnel>,
    /// Usage of each tunnel, by slot. A released slot goes to `free` and is reused.
    rows: Vec<TunnelUsage>,
    free: Vec<u32>,
    /// The last day a slot counted on. The first count on another day moves every slot's earlier-day counts into the
    /// day's totals before anything is counted on it, so earlier days' keys take their rows first, as when each frame
    /// counted straight into the totals.
    counted_day: u32,
    /// Per bot, the oldest selection generation still admitted.
    bot_generations: HashMap<String, u64>,
    /// Bytes and closed tunnels not yet in a batch, each on the UTC day it happened.
    usage: BTreeMap<UsageKey, (u64, u64)>,
    batch: Option<UsageBatch>,
    seq: u64,
    serial: u64,
    /// The day to count on instead of the clock's (tests).
    #[cfg(test)]
    day: Option<String>,
}

/// A grant Python asks for: the tunnel, and the exit's policy as Python read it.
#[derive(Debug, Deserialize, Serialize)]
pub(super) struct Grant {
    pub id: String,
    pub runner_id: String,
    pub exit: String,
    pub bot: String,
    pub host: String,
    pub port: u16,
    pub day: String,
    pub used: u64,
    /// The bot's selection generation as Python read it.
    #[serde(default)]
    pub bot_generation: u64,
    pub policy: Policy,
}

#[derive(Deserialize, Serialize)]
pub(super) struct ModelBinding {
    runner_id: String,
    exit: String,
    attempt_id: String,
    owner: String,
    plan: String,
    revision: u64,
    generation: u64,
    provider: String,
}

#[derive(Deserialize)]
struct ModelGrant {
    id: String,
    #[serde(flatten)]
    binding: ModelBinding,
}

struct Redemption {
    binding: ModelBinding,
    ticket: Option<String>,
    expires: Instant,
}

/// The bot computer's ticket, the two socket slots, the tunnel's cancellation and its usage slot.
type Admitted = (
    String,
    oneshot::Receiver<WebSocket>,
    oneshot::Receiver<WebSocket>,
    watch::Receiver<Option<Close>>,
    Option<u32>,
);

#[derive(Clone, Copy, PartialEq, Debug)]
pub(super) enum Side {
    Client,
    Exit,
}

fn same(a: &str, b: &str) -> bool {
    bool::from(Sha256::digest(a.as_bytes()).ct_eq(&Sha256::digest(b.as_bytes())))
}

/// A hostname the exit may be asked to resolve: letters, digits, dots, hyphens and underscores, or an IP literal
/// (an IPv6 one in brackets is passed without them). The exit computer checks the address it resolves to.
pub(super) fn valid_host(host: &str) -> bool {
    !host.is_empty()
        && host.len() <= 253
        && (host.parse::<std::net::IpAddr>().is_ok()
            || host
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_')))
}

impl Exits {
    fn today(&self) -> u32 {
        #[cfg(test)]
        if let Some(day) = &self.day {
            return days_from_civil(day);
        }
        utc_day()
    }

    /// The number of an exit, numbered on first sight.
    fn number(&mut self, exit: &str) -> usize {
        if let Some(&n) = self.budgets.numbers.get(exit) {
            return n as usize;
        }
        let n = self.budgets.counted.len();
        self.budgets.numbers.insert(exit.to_owned(), n as u32);
        self.budgets.days.push(u32::MAX);
        self.budgets.counted.push((String::new(), 0));
        self.policies.push(None);
        n
    }

    /// The exit's byte count for `day`; a new day starts at zero.
    fn budget(&mut self, exit_no: usize, day: u32) -> &mut u64 {
        if self.budgets.days[exit_no] != day {
            self.budgets.days[exit_no] = day;
            self.budgets.counted[exit_no] = (civil_date(i64::from(day)), 0);
        }
        &mut self.budgets.counted[exit_no].1
    }

    /// Moves a slot's counts into the day's totals, under the key they were counted on.
    fn flush(&mut self, usage: u32) {
        let row = &mut self.rows[usage as usize];
        if !row.dirty {
            return;
        }
        row.dirty = false;
        let (bytes, tunnels) = (
            std::mem::take(&mut row.bytes),
            std::mem::take(&mut row.tunnels),
        );
        let key = self.key_of(usage);
        self.count(key, bytes, tunnels);
    }

    /// The (exit, runner, bot, host, day) key slot `usage` counts under.
    fn key_of(&self, usage: u32) -> UsageKey {
        let row = &self.rows[usage as usize];
        (
            row.exit.clone(),
            row.runner_id.clone(),
            row.bot.clone(),
            row.host.clone(),
            civil_date(i64::from(row.day)),
        )
    }

    fn flush_all(&mut self) {
        for usage in 0..self.rows.len() {
            self.flush(usage as u32);
        }
    }

    /// Starts slot `usage` on `day`: the counts it has move to the day they were counted on first.
    fn roll(&mut self, usage: u32, day: u32) {
        if self.counted_day != day {
            self.counted_day = day;
            for other in 0..self.rows.len() {
                if self.rows[other].day != day {
                    self.flush(other as u32);
                }
            }
        }
        if self.rows[usage as usize].day != day {
            self.flush(usage);
            self.rows[usage as usize].day = day;
        }
    }

    fn alloc_row(&mut self, row: TunnelUsage) -> u32 {
        match self.free.pop() {
            Some(usage) => {
                self.rows[usage as usize] = row;
                usage
            }
            None => {
                self.rows.push(row);
                (self.rows.len() - 1) as u32
            }
        }
    }

    /// The tunnel's task is over: its counts go into the day's totals and the slot is free for the next tunnel.
    fn release(&mut self, usage: u32) {
        self.flush(usage);
        self.rows[usage as usize] = TunnelUsage::default();
        self.free.push(usage);
    }

    fn count(&mut self, key: UsageKey, bytes: u64, tunnels: u64) {
        if self.usage.len() < USAGE_ROWS || self.usage.contains_key(&key) {
            let row = self.usage.entry(key).or_default();
            row.0 += bytes;
            row.1 += tunnels;
        }
    }

    pub(super) fn close(&mut self, tid: &str, close: Close) {
        if let Some(t) = self.tunnels.remove(tid) {
            let _ = t.cancel.send(Some(close));
            if let Some(r) = t.redemption {
                let owner = &r.binding.owner;
                let count = self.model_owners.get_mut(owner).unwrap();
                *count -= 1;
                if *count == 0 {
                    self.model_owners.remove(owner);
                }
            }
            let Some(usage) = t.usage else { return };
            let day = self.today();
            self.roll(usage, day);
            let row = &mut self.rows[usage as usize];
            row.open = false;
            row.dirty = true;
            row.tunnels += 1;
            // Into the day's totals now, not at release: admission counts those totals, so a tunnel admitted
            // before this one's task releases its slot must see its row.
            self.flush(usage);
        }
    }

    fn close_where(&mut self, keep: impl Fn(&Tunnel) -> bool, close: Close) -> usize {
        let gone = self
            .tunnels
            .iter()
            .filter(|(_, t)| !keep(t))
            .map(|(tid, _)| tid.clone())
            .collect::<Vec<_>>();
        for tid in &gone {
            self.close(tid, close.clone());
        }
        gone.len()
    }

    fn drop_link(&mut self, exit: &str, close: Close) {
        if let Some(link) = self.links.remove(exit) {
            let _ = link.cancel.send(Some(close));
        }
    }

    /// Every tunnel and link closes (lease lost, relay stopping).
    pub(super) fn close_all(&mut self, close: Close) {
        self.close_where(|_| false, close.clone());
        for exit in self.links.keys().cloned().collect::<Vec<_>>() {
            self.drop_link(&exit, close.clone());
        }
        for (_, link) in self.model_links.drain() {
            let _ = link.cancel.send(Some(close.clone()));
        }
    }

    /// A new Python lease: it pushes its policies and generations again, and every grant carries them. Usage and the
    /// day's budgets stay: they are bytes that moved.
    pub(super) fn restart(&mut self, close: Close) {
        self.close_all(close);
        self.policies.iter_mut().for_each(|p| *p = None);
        self.bot_generations.clear();
        self.model_generations.clear();
    }

    /// From `generation` on only grants of that bot read at it or later are admitted; tunnels opened under an older
    /// one close (its exit changed, or it moved to another computer).
    pub(super) fn fence_bot(&mut self, bot: &str, generation: u64, reason: &str) -> usize {
        let min = self.bot_generations.entry(bot.to_owned()).or_default();
        if generation <= *min {
            return 0;
        }
        *min = generation;
        self.close_where(
            |t| t.usage.is_none() || t.bot != bot || t.bot_generation >= generation,
            Close::new(4403, reason),
        )
    }

    /// Install `policy` unless a newer one is already here, then close what it no longer allows.
    pub(super) fn set_policy(
        &mut self,
        exit: &str,
        policy: Policy,
    ) -> std::result::Result<usize, &'static str> {
        let exit_no = self.number(exit);
        if self.policies[exit_no]
            .as_ref()
            .is_some_and(|p| p.generation > policy.generation)
        {
            return Err("stale exit policy");
        }
        let closed = self.close_where(
            |t| t.usage.is_none() || t.exit != exit || policy.allows(&t.bot),
            Close::new(4403, "exit_not_shared"),
        );
        if !policy.sharing {
            self.drop_link(exit, Close::new(4403, "sharing turned off"));
        }
        self.policies[exit_no] = Some(policy);
        Ok(closed)
    }

    /// Close one bot's tunnels, or close a removed computer's tunnels and model link.
    pub(super) fn close_matching(
        &mut self,
        bot: Option<&str>,
        exit: Option<&str>,
        reason: &str,
    ) -> usize {
        let close = Close::new(4403, reason);
        if let Some(exit) = exit.filter(|_| bot.is_none()) {
            if let Some(link) = self.model_links.remove(exit) {
                let _ = link.cancel.send(Some(close.clone()));
            }
        }
        self.close_where(
            |t| {
                if let Some(r) = &t.redemption {
                    return bot.is_some()
                        || exit.is_none_or(|e| t.exit != e && r.binding.runner_id != e);
                }
                !(bot.is_none_or(|b| t.bot == b) && exit.is_none_or(|e| t.exit == e))
            },
            close,
        )
    }

    /// Counts `n` bytes against the tunnel in slot `usage` and its exit's day budget, on the day they move: an index
    /// and adds, no allocation. Past the cap every tunnel through that exit closes.
    fn spend_row(&mut self, usage: u32, n: u64) -> std::result::Result<(), Close> {
        if !self.rows[usage as usize].open {
            return Err(Close::new(1000, ""));
        }
        let day = self.today();
        self.roll(usage, day);
        if !self.rows[usage as usize].dirty {
            // The slot's first count since it was flushed: its key takes its row in the totals now, in first-count
            // order, as when every frame counted straight into them. Later frames only add in the slot.
            let key = self.key_of(usage);
            self.count(key, 0, 0);
        }
        let row = &mut self.rows[usage as usize];
        row.dirty = true;
        row.bytes += n;
        let exit_no = row.exit_no as usize;
        let cap = self.policies[exit_no].as_ref().map_or(0, |p| p.cap);
        let budget = self.budget(exit_no, day);
        *budget += n;
        if *budget <= cap {
            return Ok(());
        }
        let exit = self.rows[usage as usize].exit.clone();
        let close = Close::new(4429, "exit_over_cap");
        self.close_where(|t| t.usage.is_none() || t.exit != exit, close.clone());
        Err(close)
    }

    /// `spend_row` for a tunnel id, for the tests, which name their tunnels.
    #[cfg(test)]
    fn spend(&mut self, tid: &str, n: u64) -> std::result::Result<(), Close> {
        let Some(t) = self.tunnels.get(tid) else {
            return Err(Close::new(1000, ""));
        };
        let Some(usage) = t.usage else { return Ok(()) };
        self.spend_row(usage, n)
    }

    /// Admit a tunnel: the exit shares with this bot, is connected and is under its cap. Returns the bot computer's
    /// ticket, the exit's ticket and the open message to send down the exit's link.
    fn admit(&mut self, g: &Grant) -> std::result::Result<Admitted, Error> {
        if [&g.id, &g.runner_id, &g.exit, &g.bot]
            .iter()
            .any(|v| v.is_empty() || v.len() > 128)
            || g.day.len() != 10
            || !valid_host(&g.host)
            || !matches!(g.port, 80 | 443)
        {
            return Err(error(StatusCode::BAD_REQUEST, "invalid exit grant"));
        }
        if self.tunnels.contains_key(&g.id) {
            return Err(error(StatusCode::CONFLICT, "conflicting grant"));
        }
        let oldest = self.bot_generations.get(&g.bot).copied().unwrap_or(0);
        if g.bot_generation < oldest {
            return Err(error(StatusCode::CONFLICT, "exit_stale"));
        }
        let exit_no = self.number(&g.exit);
        if self.policies[exit_no]
            .as_ref()
            .is_some_and(|p| p.generation > g.policy.generation)
        {
            return Err(error(StatusCode::CONFLICT, "exit_stale"));
        }
        if self.policies[exit_no]
            .as_ref()
            .is_none_or(|p| p.generation < g.policy.generation)
        {
            // A newer policy arriving with a grant closes what it no longer allows, as a pushed one does.
            let _ = self.set_policy(&g.exit, g.policy.clone());
        }
        let policy = self.policies[exit_no].as_ref().unwrap_or(&g.policy);
        if !policy.allows(&g.bot) {
            return Err(error(StatusCode::FORBIDDEN, "exit_not_shared"));
        }
        let cap = policy.cap;
        let Some(link) = self.links.get(&g.exit) else {
            return Err(error(StatusCode::CONFLICT, "exit_offline"));
        };
        let link_open = link.open.clone();
        // What Python recorded counts only for the day it was read on; it never lowers what is counted here.
        let today = self.today();
        let budget = self.budget(exit_no, today);
        if g.day == civil_date(i64::from(today)) {
            *budget = (*budget).max(g.used);
        }
        if *budget >= cap {
            return Err(error(StatusCode::TOO_MANY_REQUESTS, "exit_over_cap"));
        }
        // Every slot's counts into the day's totals first, so the row limit sees each key counted so far (a tunnel open
        // across midnight holds yesterday's key in its slot): once per admit, never per frame.
        self.flush_all();
        if self.busy(&g.exit) || self.usage.len() + self.rows.len() - self.free.len() >= USAGE_ROWS
        {
            return Err(error(StatusCode::TOO_MANY_REQUESTS, "exit_busy"));
        }
        let (client_ticket, exit_ticket) = (id() + &id(), id() + &id());
        let open = json!({"op": "open", "id": g.id, "host": g.host, "port": g.port, "ticket": exit_ticket}).to_string();
        if link_open.send(open).is_err() {
            return Err(error(StatusCode::CONFLICT, "exit_offline"));
        }
        self.fence_bot(&g.bot, g.bot_generation, "browser exit changed");
        let usage = self.alloc_row(TunnelUsage {
            open: true,
            exit: g.exit.clone(),
            exit_no: exit_no as u32,
            runner_id: g.runner_id.clone(),
            bot: g.bot.clone(),
            host: g.host.clone(),
            day: today,
            ..TunnelUsage::default()
        });
        Ok(self.register(
            &g.id,
            &g.exit,
            &g.bot,
            g.bot_generation,
            Some(usage),
            client_ticket,
            exit_ticket,
            None,
        ))
    }

    // Browser and model tunnels share the global and per-exit caps.
    fn busy(&self, exit: &str) -> bool {
        self.tunnels.len() >= TUNNELS
            || self.tunnels.values().filter(|t| t.exit == exit).count() >= TUNNELS_PER_EXIT
    }

    pub(super) fn live_model_owners(&self) -> HashMap<&str, u64> {
        self.model_owners
            .keys()
            .map(|owner| (owner.as_str(), self.model_generations[owner]))
            .collect()
    }

    pub(super) fn live_model_links(&self) -> HashMap<&str, u64> {
        self.model_links
            .iter()
            .map(|(id, link)| (id.as_str(), link.serial))
            .collect()
    }

    pub(super) fn fence_model(&mut self, owner: &str, generation: u64) -> usize {
        let min = self.model_generations.entry(owner.to_owned()).or_default();
        if generation <= *min {
            return 0;
        }
        *min = generation;
        self.close_where(
            |t| {
                t.redemption
                    .as_ref()
                    .is_none_or(|r| r.binding.owner != owner || r.binding.generation >= generation)
            },
            Close::new(4403, "model_exit_stale"),
        )
    }

    fn admit_model(
        &mut self,
        tid: &str,
        binding: ModelBinding,
    ) -> std::result::Result<Admitted, Error> {
        let b = &binding;
        if [tid, &b.runner_id, &b.exit, &b.attempt_id, &b.owner, &b.plan]
            .iter()
            .any(|v| v.is_empty() || v.len() > 128)
            || b.generation == 0
            || !matches!(b.provider.as_str(), "claude" | "codex")
        {
            return Err(error(StatusCode::BAD_REQUEST, "invalid model exit grant"));
        }
        if self.tunnels.contains_key(tid)
            || self
                .model_generations
                .get(&b.owner)
                .is_some_and(|g| *g > b.generation)
        {
            return Err(error(StatusCode::CONFLICT, "model_exit_stale"));
        }
        self.fence_model(&b.owner, b.generation);
        let offline = || error(StatusCode::CONFLICT, "model_exit_offline");
        let link = self.model_links.get(&b.exit).ok_or_else(offline)?;
        if self.busy(&b.exit) {
            return Err(error(StatusCode::TOO_MANY_REQUESTS, "exit_busy"));
        }
        let (client_ticket, exit_ticket) = (id() + &id(), id() + &id());
        let open = json!({"op": "open", "kind": "model", "id": tid, "ticket": exit_ticket});
        link.open.send(open.to_string()).map_err(|_| offline())?;
        *self.model_owners.entry(b.owner.clone()).or_default() += 1;
        let exit = b.exit.clone();
        let redemption = Redemption {
            binding,
            ticket: Some(exit_ticket.clone()),
            expires: Instant::now() + ANSWER,
        };
        Ok(self.register(
            tid,
            &exit,
            "",
            0,
            None,
            client_ticket,
            exit_ticket,
            Some(redemption),
        ))
    }

    #[allow(clippy::too_many_arguments)] // Both kinds share the same socket slots and cancellation.
    fn register(
        &mut self,
        tid: &str,
        exit: &str,
        bot: &str,
        bot_generation: u64,
        usage: Option<u32>,
        client_ticket: String,
        exit_ticket: String,
        redemption: Option<Redemption>,
    ) -> Admitted {
        let (ctx, crx) = oneshot::channel();
        let (etx, erx) = oneshot::channel();
        let (cancel, canceled) = watch::channel(None);
        self.tunnels.insert(
            tid.to_owned(),
            Tunnel {
                exit: exit.to_owned(),
                bot: bot.to_owned(),
                bot_generation,
                usage,
                redemption,
                client_ticket: Some(client_ticket.clone()),
                exit_ticket: Some(exit_ticket),
                client: Some(ctx),
                exit_side: Some(etx),
                cancel,
            },
        );
        (client_ticket, crx, erx, canceled, usage)
    }

    pub(super) fn redeem(
        &mut self,
        tid: &str,
        runner: &str,
        ticket: &str,
    ) -> std::result::Result<Value, Error> {
        let stale = || error(StatusCode::CONFLICT, "model_exit_stale");
        let r = self
            .tunnels
            .get_mut(tid)
            .and_then(|t| t.redemption.as_mut())
            .ok_or_else(stale)?;
        if r.binding.exit != runner || ticket.len() != 64 {
            return Err(error(StatusCode::FORBIDDEN, "model_exit_forbidden"));
        }
        let expected = r
            .ticket
            .as_deref()
            .filter(|_| Instant::now() < r.expires)
            .ok_or_else(stale)?;
        if !same(expected, ticket) {
            return Err(error(StatusCode::FORBIDDEN, "model_exit_forbidden"));
        }
        r.ticket = None;
        Ok(json!({"binding": r.binding}))
    }

    /// The socket slot a ticket opens, once.
    fn take(&mut self, tid: &str, ticket: &str, side: Side) -> Option<oneshot::Sender<WebSocket>> {
        let t = self.tunnels.get_mut(tid)?;
        let slot = match side {
            Side::Client => &mut t.client_ticket,
            Side::Exit => &mut t.exit_ticket,
        };
        if !slot.as_ref().is_some_and(|s| same(s, ticket)) {
            return None;
        }
        *slot = None;
        match side {
            Side::Client => t.client.take(),
            Side::Exit => t.exit_side.take(),
        }
    }

    pub(super) fn acknowledge(&mut self, ids: &[String]) {
        if self.batch.as_ref().is_some_and(|b| ids.contains(&b.id)) {
            self.batch = None;
        }
    }

    /// The batch for this heartbeat: the unacknowledged one, or the usage counted since, open tunnels included, so a
    /// restart loses at most one heartbeat's bytes.
    pub(super) fn usage_batch(&mut self) -> Option<UsageBatch> {
        if self.batch.is_none() {
            self.flush_all();
        }
        if self.batch.is_none() && !self.usage.is_empty() {
            let keys = self
                .usage
                .keys()
                .take(BATCH_ROWS)
                .cloned()
                .collect::<Vec<_>>();
            let rows = keys
                .into_iter()
                .map(|key| {
                    let (bytes, tunnels) = self.usage.remove(&key).unwrap_or_default();
                    let (exit, runner_id, bot, host, day) = key;
                    UsageRow {
                        exit,
                        runner_id,
                        bot,
                        host,
                        day,
                        bytes,
                        tunnels,
                    }
                })
                .collect();
            self.seq += 1;
            self.batch = Some(UsageBatch {
                id: id(),
                seq: self.seq,
                rows,
            });
        }
        self.batch.clone()
    }

    /// Whether every byte counted has reached Python: none waits in a slot, in the usage map or in a batch.
    pub(super) fn drained(&self) -> bool {
        self.usage.is_empty() && self.batch.is_none() && self.rows.iter().all(|row| !row.dirty)
    }

    /// Rows not yet acknowledged by Python.
    pub(super) fn backlog(&mut self) -> usize {
        self.flush_all();
        self.usage.len() + self.batch.as_ref().map_or(0, |b| b.rows.len())
    }

    #[cfg(test)]
    fn connect_link(&mut self, exit: &str) -> mpsc::UnboundedReceiver<String> {
        let (open, rx) = mpsc::unbounded_channel();
        let (cancel, _) = watch::channel(None);
        self.serial += 1;
        self.links.insert(
            exit.to_owned(),
            Link {
                serial: self.serial,
                open,
                cancel,
            },
        );
        rx
    }
}

/// The control command: admit the tunnel and start its task. The answer carries the bot computer's ticket.
pub(super) fn grant(
    app: &App,
    exits: &mut Exits,
    value: Value,
) -> std::result::Result<Value, Error> {
    let invalid = || error(StatusCode::BAD_REQUEST, "invalid exit grant");
    let (tid, admitted) = match value
        .get("kind")
        .map(Value::as_str)
        .unwrap_or(Some("browser"))
    {
        Some("model") => {
            let g: ModelGrant = serde_json::from_value(value).map_err(|_| invalid())?;
            let admitted = exits.admit_model(&g.id, g.binding)?;
            (g.id, admitted)
        }
        Some("browser") => {
            let g: Grant = serde_json::from_value(value).map_err(|_| invalid())?;
            if g.policy.bots.len() > 1024 {
                return Err(invalid());
            }
            let admitted = exits.admit(&g)?;
            (g.id, admitted)
        }
        _ => return Err(invalid()),
    };
    let (ticket, client, exit, canceled, usage) = admitted;
    tokio::spawn(tunnel_task(app.clone(), tid, client, exit, canceled, usage));
    Ok(json!({"ticket": ticket}))
}

/// The exit computer's link on the private listener, where its address is not known.
pub(super) async fn link(
    State(app): State<App>,
    headers: HeaderMap,
    ws: WebSocketUpgrade,
) -> Response {
    link_seen(app, headers, ws, None).await
}

/// The exit computer's link. Python checks its runner token and that its owner shares it. `seen` is the address it
/// connects from (gateway.rs `client_ip`): the first message tells the exit, which refuses to dial it, since behind
/// NAT it is the router's public address and reaches the router or a service forwarded at home.
pub(super) async fn link_seen(
    app: App,
    headers: HeaderMap,
    ws: WebSocketUpgrade,
    seen: Option<std::net::IpAddr>,
) -> Response {
    let model = match headers.get("x-tico-exit-kind").map(|v| v.as_bytes()) {
        None | Some(b"browser") => false,
        Some(b"model") => true,
        _ => return StatusCode::FORBIDDEN.into_response(),
    };
    let kind = if model { "model" } else { "browser" };
    // Python's answer holds for the lease it was asked under: a link is registered only while that lease is current.
    let lease = {
        let mut hub = app.hub.lock().unwrap();
        hub.sweep();
        hub.lease.as_ref().map(|(key, _)| key.clone())
    };
    let Some(exit) = sharing_exit(&app, &headers, kind).await else {
        return StatusCode::FORBIDDEN.into_response();
    };
    ws.on_upgrade(move |socket| link_task(app, exit, socket, seen, model, lease))
}

/// The exit computer a request's runner token names, when Python says its owner shares it.
async fn sharing_exit(app: &App, headers: &HeaderMap, kind: &str) -> Option<String> {
    let bearer = headers
        .get("authorization")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    if bearer.is_empty() || bearer.len() > 8192 {
        return None;
    }
    let answer = app
        .policy_answer(json!({"kind": "exit_link", "authorization": bearer, "exit_kind": kind}))
        .await;
    answer
        .as_ref()
        .and_then(|a| a["runner_id"].as_str())
        .filter(|r| !r.is_empty() && r.len() <= 128)
        .map(str::to_owned)
}

/// The address a sharing exit's request came from. The exit asks once over IPv4 and once over IPv6, since its link
/// shows only the family it happened to use, and refuses each answer as its own address.
pub(super) async fn seen(app: App, headers: HeaderMap, seen: Option<std::net::IpAddr>) -> Response {
    if sharing_exit(&app, &headers, "browser").await.is_none() {
        return StatusCode::FORBIDDEN.into_response();
    }
    match seen {
        Some(ip) => axum::Json(json!({"seen": ip.to_string()})).into_response(),
        None => (
            StatusCode::BAD_REQUEST,
            axum::Json(json!({"error": "the relay can't read this request's address"})),
        )
            .into_response(),
    }
}

async fn link_task(
    app: App,
    exit: String,
    mut socket: WebSocket,
    seen: Option<std::net::IpAddr>,
    model: bool,
    lease: Option<String>,
) {
    let hello =
        json!({"op": "hello", "seen": seen.iter().map(|ip| ip.to_string()).collect::<Vec<_>>()});
    if !matches!(
        tokio::time::timeout(WRITE, socket.send(Message::Text(hello.to_string().into()))).await,
        Ok(Ok(()))
    ) {
        return;
    }
    let (open, mut opens) = mpsc::unbounded_channel();
    let (cancel, mut canceled) = watch::channel(None);
    let registered = {
        let mut hub = app.hub.lock().unwrap();
        hub.sweep();
        let current = hub.lease.as_ref().map(|(key, _)| key);
        if current.is_none() || current != lease.as_ref() || hub.stopping || hub.shutdown {
            Err(Close::new(1012, "relay stopped"))
        } else if !model
            && hub
                .exits
                .budgets
                .numbers
                .get(&exit)
                .and_then(|&n| hub.exits.policies[n as usize].as_ref())
                .is_some_and(|p| !p.sharing)
        {
            Err(Close::new(4403, "sharing turned off"))
        } else {
            hub.exits.serial += 1;
            let serial = hub.exits.serial;
            let links = if model {
                &mut hub.exits.model_links
            } else {
                &mut hub.exits.links
            };
            let old = links.insert(
                exit.clone(),
                Link {
                    serial,
                    open,
                    cancel,
                },
            );
            if let Some(old) = old {
                let _ = old
                    .cancel
                    .send(Some(Close::new(4409, "replaced by a newer link")));
                if model {
                    hub.exits.close_where(
                        |t| t.usage.is_some() || t.exit != exit,
                        Close::new(4409, "model_exit_offline"),
                    );
                }
            }
            Ok(serial)
        }
    };
    let serial = match registered {
        Ok(serial) => serial,
        Err(close) => {
            close_socket(&mut socket, &close).await;
            return;
        }
    };
    let mut ping = tokio::time::interval(LINK_PING);
    let outcome = loop {
        tokio::select! {
            _ = canceled.changed() => break canceled.borrow().clone().unwrap_or_else(|| Close::new(1012, "relay stopped")),
            Some(text) = opens.recv() => {
                if !matches!(tokio::time::timeout(WRITE, socket.send(Message::Text(text.into()))).await, Ok(Ok(()))) {
                    break Close::new(1011, "slow exit");
                }
            },
            _ = ping.tick() => {
                if !matches!(tokio::time::timeout(WRITE, socket.send(Message::Ping(Vec::new().into()))).await, Ok(Ok(()))) {
                    break Close::new(1011, "slow exit");
                }
            },
            message = socket.recv() => match message {
                Some(Ok(Message::Close(_))) | Some(Err(_)) | None => break Close::new(1000, ""),
                _ => {}
            },
        }
    };
    {
        let mut hub = app.hub.lock().unwrap();
        let links = if model {
            &mut hub.exits.model_links
        } else {
            &mut hub.exits.links
        };
        if links.get(&exit).is_some_and(|l| l.serial == serial) {
            links.remove(&exit);
            if model {
                hub.exits.close_where(
                    |t| t.usage.is_some() || t.exit != exit,
                    Close::new(4403, "model_exit_offline"),
                );
            }
        }
    }
    close_socket(&mut socket, &outcome).await;
}

#[derive(Deserialize)]
pub(super) struct TicketQuery {
    #[serde(default)]
    ticket: String,
}

pub(super) async fn client(
    State(app): State<App>,
    Path(tid): Path<String>,
    Query(query): Query<TicketQuery>,
    ws: WebSocketUpgrade,
) -> Response {
    attach(app, tid, query.ticket, Side::Client, ws)
}

pub(super) async fn exit_side(
    State(app): State<App>,
    Path(tid): Path<String>,
    Query(query): Query<TicketQuery>,
    ws: WebSocketUpgrade,
) -> Response {
    attach(app, tid, query.ticket, Side::Exit, ws)
}

fn attach(app: App, tid: String, ticket: String, side: Side, ws: WebSocketUpgrade) -> Response {
    if ticket.len() != 64 || tid.len() > 128 {
        return StatusCode::FORBIDDEN.into_response();
    }
    let sender = app.hub.lock().unwrap().exits.take(&tid, &ticket, side);
    match sender {
        Some(sender) => ws
            .max_message_size(2 * FRAME)
            .max_frame_size(2 * FRAME)
            .write_buffer_size(65536)
            .max_write_buffer_size(2 * FRAME + 65536)
            .on_upgrade(move |socket| async move {
                let _ = sender.send(socket);
            }),
        None => StatusCode::FORBIDDEN.into_response(),
    }
}

async fn tunnel_task(
    app: App,
    tid: String,
    mut client_rx: oneshot::Receiver<WebSocket>,
    mut exit_rx: oneshot::Receiver<WebSocket>,
    mut canceled: watch::Receiver<Option<Close>>,
    usage: Option<u32>,
) {
    let deadline = Instant::now() + ANSWER;
    let (mut client, mut exit) = (None, None);
    let outcome = loop {
        if let Some(close) = canceled.borrow().clone() {
            break close;
        }
        if let (Some(c), Some(e)) = (&mut client, &mut exit) {
            break pump(&app, usage, c, e, &mut canceled).await;
        }
        tokio::select! {
            _ = canceled.changed() => { if let Some(close) = canceled.borrow().clone() { break close; } },
            _ = tokio::time::sleep_until(deadline.into()) => break Close::new(4404, if client.is_none() { "bot computer did not connect" } else { "exit_no_answer" }),
            socket = &mut client_rx, if client.is_none() => match socket {
                Ok(s) => client = Some(s), Err(_) => break Close::new(1000, "closed"),
            },
            socket = &mut exit_rx, if exit.is_none() => match socket {
                Ok(s) => exit = Some(s), Err(_) => break Close::new(1000, "closed"),
            },
        }
    };
    {
        let mut hub = app.hub.lock().unwrap();
        hub.exits.close(&tid, outcome.clone());
        if let Some(usage) = usage {
            hub.exits.release(usage);
        }
    }
    if let Some(s) = client.as_mut() {
        close_socket(s, &outcome).await;
    }
    if let Some(s) = exit.as_mut() {
        close_socket(s, &outcome).await;
    }
}

/// Bytes both ways until either end closes, the cap or the time limit passes, or Python's policy closes the tunnel.
/// The exit's own close reason (a refused address) reaches the bot computer unchanged.
async fn pump(
    app: &App,
    usage: Option<u32>,
    client: &mut WebSocket,
    exit: &mut WebSocket,
    cancel: &mut watch::Receiver<Option<Close>>,
) -> Close {
    let deadline = Instant::now() + TUNNEL_SESSION;
    let (mut cs, mut cr) = client.split();
    let (mut es, mut er) = exit.split();
    let spend = |n: usize| {
        usage.map_or(Ok(()), |slot| {
            app.hub.lock().unwrap().exits.spend_row(slot, n as u64)
        })
    };
    let up = async {
        while let Some(Ok(message)) = cr.next().await {
            match message {
                Message::Binary(bytes) => {
                    if let Err(close) = spend(bytes.len()) {
                        return close;
                    }
                    if !matches!(
                        tokio::time::timeout(TUNNEL_WRITE, es.send(Message::Binary(bytes))).await,
                        Ok(Ok(()))
                    ) {
                        return Close::new(1011, "slow exit");
                    }
                }
                Message::Close(_) => return Close::new(1000, ""),
                _ => {}
            }
        }
        Close::new(1000, "")
    };
    let down = async {
        let mut remaining_status = if usage.is_some() { 1 } else { 2 };
        while let Some(Ok(message)) = er.next().await {
            let message = match message {
                Message::Binary(bytes) => {
                    if let Err(close) = spend(bytes.len()) {
                        return close;
                    }
                    Message::Binary(bytes)
                }
                // A model exit can report a refusal after it has redeemed and accepted the socket.
                Message::Text(text) if remaining_status > 0 && text.len() <= 1024 => {
                    remaining_status -= 1;
                    Message::Text(text)
                }
                Message::Close(frame) => {
                    return frame.map_or(Close::new(1000, ""), |f| {
                        Close::new(f.code, &f.reason.chars().take(100).collect::<String>())
                    })
                }
                _ => continue,
            };
            if !matches!(
                tokio::time::timeout(TUNNEL_WRITE, cs.send(message)).await,
                Ok(Ok(()))
            ) {
                return Close::new(1011, "slow bot computer");
            }
        }
        Close::new(1000, "")
    };
    tokio::select! {
        close = up => close,
        close = down => close,
        _ = tokio::time::sleep_until(deadline.into()) => Close::new(4408, "time limit"),
        _ = cancel.changed() => cancel.borrow().clone().unwrap_or_else(|| Close::new(1012, "relay stopped")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn policy(generation: u64, bots: &[&str], cap: u64) -> Policy {
        Policy {
            generation,
            sharing: true,
            bots: bots.iter().map(|b| b.to_string()).collect(),
            cap,
        }
    }

    /// Exits counting on 2026-11-01.
    fn exits() -> Exits {
        Exits {
            day: Some("2026-11-01".into()),
            ..Exits::default()
        }
    }

    fn grant(tid: &str, bot: &str, generation: u64, used: u64) -> Grant {
        Grant {
            id: tid.into(),
            runner_id: "bot-computer".into(),
            exit: "laptop".into(),
            bot: bot.into(),
            host: "www.acme.example".into(),
            port: 443,
            day: "2026-11-01".into(),
            used,
            bot_generation: 1,
            policy: policy(generation, &["ops"], 1000),
        }
    }

    fn code(result: std::result::Result<impl Sized, Error>) -> String {
        match result {
            Ok(_) => "ok".into(),
            Err((_, body)) => body.0["error"].as_str().unwrap().into(),
        }
    }

    #[test]
    fn a_tunnel_is_refused_unless_the_exit_shares_with_the_bot_is_connected_and_under_its_cap() {
        let mut exits = exits();
        assert_eq!(code(exits.admit(&grant("t1", "ops", 1, 0))), "exit_offline");
        let mut opens = exits.connect_link("laptop");
        assert_eq!(
            code(exits.admit(&grant("t2", "sales", 1, 0))),
            "exit_not_shared"
        );
        let mut wrong_port = grant("t3", "ops", 1, 0);
        wrong_port.port = 22;
        assert_eq!(code(exits.admit(&wrong_port)), "invalid exit grant");
        assert_eq!(
            code(exits.admit(&grant("t4", "ops", 1, 1000))),
            "exit_over_cap"
        );
        // Python's count is read for its own day: one from yesterday never resets today's.
        let mut yesterday = grant("t5", "ops", 1, 10);
        yesterday.day = "2026-10-31".into();
        assert_eq!(code(exits.admit(&yesterday)), "exit_over_cap");
        // The relay's next day starts at zero.
        exits.day = Some("2026-11-02".into());
        let mut tomorrow = grant("t5", "ops", 1, 10);
        tomorrow.day = "2026-11-02".into();
        assert_eq!(code(exits.admit(&tomorrow)), "ok");
        let open: Value = serde_json::from_str(&opens.try_recv().unwrap()).unwrap();
        assert_eq!(
            (open["id"].as_str(), open["port"].as_u64()),
            (Some("t5"), Some(443))
        );
        assert_eq!(open["ticket"].as_str().unwrap().len(), 64);
    }

    #[test]
    fn an_older_policy_never_replaces_a_newer_one_and_a_stale_grant_is_refused() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits
            .set_policy("laptop", policy(3, &["ops"], 1000))
            .unwrap();
        assert_eq!(
            exits.set_policy("laptop", policy(2, &["ops", "sales"], 1000)),
            Err("stale exit policy")
        );
        assert_eq!(code(exits.admit(&grant("t1", "ops", 2, 0))), "exit_stale");
        assert_eq!(code(exits.admit(&grant("t2", "ops", 3, 0))), "ok");
    }

    #[test]
    fn taking_a_bot_off_or_turning_sharing_off_closes_its_tunnels_and_the_link() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits.admit(&grant("t1", "ops", 1, 0)).unwrap();
        let mut cancel = exits.tunnels["t1"].cancel.subscribe();
        assert_eq!(
            exits.set_policy("laptop", policy(2, &["sales"], 1000)),
            Ok(1)
        );
        assert_eq!(
            cancel
                .borrow_and_update()
                .as_ref()
                .map(|c| c.reason.clone()),
            Some("exit_not_shared".into())
        );
        assert_eq!(exits.usage_batch().unwrap().rows[0].tunnels, 1);
        let mut off = policy(3, &["sales"], 1000);
        off.sharing = false;
        exits.set_policy("laptop", off).unwrap();
        assert!(!exits.links.contains_key("laptop"));
    }

    #[test]
    fn a_newer_policy_on_a_grant_closes_tunnels_it_no_longer_allows() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits.admit(&grant("t1", "ops", 1, 0)).unwrap();
        let mut cancel = exits.tunnels["t1"].cancel.subscribe();
        let mut newer = grant("t2", "sales", 2, 0);
        newer.policy = policy(2, &["sales"], 1000);
        assert_eq!(code(exits.admit(&newer)), "ok");
        assert!(!exits.tunnels.contains_key("t1"));
        assert_eq!(
            cancel
                .borrow_and_update()
                .as_ref()
                .map(|c| c.reason.clone()),
            Some("exit_not_shared".into())
        );
        // Sharing turned off on a grant drops the link too.
        let mut off = grant("t3", "sales", 3, 0);
        off.policy = policy(3, &["sales"], 1000);
        off.policy.sharing = false;
        assert_eq!(code(exits.admit(&off)), "exit_not_shared");
        assert!(exits.tunnels.is_empty());
        assert!(!exits.links.contains_key("laptop"));
    }

    #[test]
    fn bytes_past_the_daily_cap_close_every_tunnel_through_that_exit() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits.admit(&grant("t1", "ops", 1, 900)).unwrap();
        exits.admit(&grant("t2", "ops", 1, 0)).unwrap();
        assert!(exits.spend("t1", 60).is_ok());
        assert_eq!(exits.spend("t2", 60).unwrap_err().reason, "exit_over_cap");
        assert!(exits.tunnels.is_empty());
        let rows = exits.usage_batch().unwrap().rows;
        assert_eq!((rows.len(), rows[0].bytes, rows[0].tunnels), (1, 120, 2));
        assert_eq!(
            code(exits.admit(&grant("t3", "ops", 1, 0))),
            "exit_over_cap"
        );
    }

    #[test]
    fn bytes_count_on_the_utc_day_they_move_and_a_new_day_has_a_fresh_cap() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits.admit(&grant("t1", "ops", 1, 900)).unwrap();
        exits.spend("t1", 90).unwrap();
        exits.day = Some("2026-11-02".into());
        // Past midnight the open tunnel goes on under the new day's cap, and its bytes count there.
        exits.spend("t1", 500).unwrap();
        exits.close("t1", Close::new(1000, ""));
        let rows = exits.usage_batch().unwrap().rows;
        let days = rows
            .iter()
            .map(|r| (r.day.as_str(), r.bytes, r.tunnels))
            .collect::<Vec<_>>();
        assert_eq!(days, [("2026-11-01", 90, 0), ("2026-11-02", 500, 1)]);
    }

    #[test]
    fn usage_goes_to_python_in_batches_resent_until_acknowledged_open_tunnels_included() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits.admit(&grant("t1", "ops", 1, 0)).unwrap();
        exits.spend("t1", 7).unwrap();
        assert!(!exits.drained());
        let first = exits.usage_batch().unwrap();
        assert_eq!((first.rows[0].bytes, first.rows[0].tunnels), (7, 0));
        exits.spend("t1", 5).unwrap();
        assert_eq!(
            exits.usage_batch().unwrap().id,
            first.id,
            "resent as it was"
        );
        exits.acknowledge(&["another".into()]);
        assert_eq!(exits.usage_batch().unwrap().id, first.id);
        exits.acknowledge(std::slice::from_ref(&first.id));
        let second = exits.usage_batch().unwrap();
        assert_ne!(second.id, first.id);
        assert_eq!(
            (first.seq, second.seq),
            (1, 2),
            "Python's mark for this boot moves past each"
        );
        assert_eq!((second.rows[0].bytes, exits.backlog()), (5, 1));
        exits.acknowledge(&[second.id]);
        assert!(exits.drained() && exits.usage_batch().is_none());
        // A new Python lease keeps the day's count: the cap is not refilled.
        exits.restart(Close::new(1012, "server restarted"));
        assert_eq!(exits.budgets["laptop"], ("2026-11-01".into(), 12));
    }

    #[test]
    fn a_bots_newer_selection_refuses_older_grants_and_closes_older_tunnels() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits.admit(&grant("t1", "ops", 1, 0)).unwrap();
        let mut cancel = exits.tunnels["t1"].cancel.subscribe();
        let mut newer = grant("t2", "ops", 1, 0);
        newer.bot_generation = 2;
        exits.admit(&newer).unwrap();
        assert!(
            cancel.borrow_and_update().is_some(),
            "the older tunnel closed"
        );
        assert!(exits.tunnels.contains_key("t2"));
        assert_eq!(code(exits.admit(&grant("t3", "ops", 1, 0))), "exit_stale");
        // Python's push after the bot's exit changed.
        assert_eq!(exits.fence_bot("ops", 3, "browser exit changed"), 1);
        assert_eq!(exits.fence_bot("ops", 2, "browser exit changed"), 0);
        newer.id = "t4".into();
        assert_eq!(code(exits.admit(&newer)), "exit_stale");
        exits.restart(Close::new(1012, "server restarted"));
        let _opens = exits.connect_link("laptop");
        assert_eq!(
            code(exits.admit(&newer)),
            "ok",
            "a new lease's grants carry the generation again"
        );
    }

    #[test]
    fn dates_are_utc_civil_dates() {
        assert_eq!(civil_date(0), "1970-01-01");
        assert_eq!(civil_date(11_016), "2000-02-29");
        assert_eq!(civil_date(20_758), "2026-11-01");
        assert_eq!(utc_today().len(), 10);
    }

    #[test]
    fn a_ticket_opens_its_own_side_once() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        let (ticket, ..) = exits.admit(&grant("t1", "ops", 1, 0)).unwrap();
        let exit_ticket = exits.tunnels["t1"].exit_ticket.clone().unwrap();
        assert!(exits.take("t1", &ticket, Side::Exit).is_none());
        assert!(exits.take("t1", &ticket, Side::Client).is_some());
        assert!(exits.take("t1", &ticket, Side::Client).is_none());
        assert!(exits.take("t1", &exit_ticket, Side::Exit).is_some());
    }

    #[test]
    fn model_exit_redemption_and_fences_are_separate_from_browser_policy() {
        let mut exits = exits();
        let _browser = exits.connect_link("laptop");
        let binding = || ModelBinding {
            runner_id: "server".into(),
            exit: "laptop".into(),
            attempt_id: "attempt".into(),
            owner: "owner".into(),
            plan: "plan".into(),
            revision: 2,
            generation: 1,
            provider: "claude".into(),
        };
        assert_eq!(
            code(exits.admit_model("offline", binding())),
            "model_exit_offline"
        );
        let (open, mut opens) = mpsc::unbounded_channel();
        let (cancel, _) = watch::channel(None);
        exits.model_links.insert(
            "laptop".into(),
            Link {
                serial: 1,
                open,
                cancel,
            },
        );
        assert_eq!(exits.live_model_links(), HashMap::from([("laptop", 1)]));
        let (_, _, _, canceled, usage) = exits.admit_model("model", binding()).unwrap();
        assert!(usage.is_none());
        assert_eq!(exits.live_model_owners(), HashMap::from([("owner", 1)]));
        let opened: Value = serde_json::from_str(&opens.try_recv().unwrap()).unwrap();
        let ticket = opened["ticket"].as_str().unwrap();
        assert!(exits.take("model", ticket, Side::Exit).is_some());
        assert_eq!(
            code(exits.redeem("model", "server", ticket)),
            "model_exit_forbidden"
        );
        assert_eq!(
            exits.redeem("model", "laptop", ticket).unwrap()["binding"]["plan"],
            "plan"
        );
        assert_eq!(
            code(exits.redeem("model", "laptop", ticket)),
            "model_exit_stale"
        );
        let mut off = policy(2, &[], 0);
        off.sharing = false;
        assert_eq!(exits.set_policy("laptop", off).unwrap(), 0);
        assert!(!exits.links.contains_key("laptop"));
        assert!(exits.model_links.contains_key("laptop"));
        assert_eq!(exits.fence_model("owner", 2), 1);
        assert!(exits.live_model_owners().is_empty());
        assert_eq!(
            canceled.borrow().as_ref().unwrap().reason,
            "model_exit_stale"
        );
        assert_eq!(
            code(exits.admit_model("stale", binding())),
            "model_exit_stale"
        );
        assert_eq!(exits.backlog(), 0);
    }

    #[test]
    fn removing_a_computer_closes_its_model_tunnels_and_its_exit_link() {
        let mut exits = exits();
        let (open, _opens) = mpsc::unbounded_channel();
        let (cancel, link_closed) = watch::channel(None);
        exits.model_links.insert(
            "laptop".into(),
            Link {
                serial: 1,
                open,
                cancel,
            },
        );
        let mut admit = |id: &str, runner_id: &str| {
            exits
                .admit_model(
                    id,
                    ModelBinding {
                        runner_id: runner_id.into(),
                        exit: "laptop".into(),
                        attempt_id: id.into(),
                        owner: "owner".into(),
                        plan: "plan".into(),
                        revision: 1,
                        generation: 1,
                        provider: "claude".into(),
                    },
                )
                .unwrap()
                .3
        };
        let removed_turn = admit("first", "server");
        let other_turn = admit("second", "worker");

        assert_eq!(
            exits.close_matching(None, Some("server"), "computer removed"),
            1
        );
        assert_eq!(
            removed_turn.borrow().as_ref().unwrap().reason,
            "computer removed"
        );
        assert!(other_turn.borrow().is_none());
        assert!(link_closed.borrow().is_none());

        assert_eq!(
            exits.close_matching(None, Some("laptop"), "computer removed"),
            1
        );
        assert_eq!(
            other_turn.borrow().as_ref().unwrap().reason,
            "computer removed"
        );
        assert_eq!(
            link_closed.borrow().as_ref().unwrap().reason,
            "computer removed"
        );
        assert!(!exits.model_links.contains_key("laptop"));
    }

    #[test]
    fn a_hostname_is_a_name_or_an_address_never_a_url_or_a_header() {
        for ok in [
            "www.acme.example",
            "10.0.0.1",
            "::1",
            "xn--acme-9qa.example",
        ] {
            assert!(valid_host(ok), "{ok}");
        }
        for bad in [
            "",
            "acme.example/path",
            "acme.example:443",
            "a b",
            "acme\r\nHost: x",
            &"a".repeat(254),
        ] {
            assert!(!valid_host(bad), "{bad}");
        }
    }

    /// The whole path over real sockets: the exit's link (its token checked by a stand-in Python), a grant, both
    /// tunnel ends, the exit's status, bytes both ways, and the usage with its byte count.
    #[tokio::test]
    async fn bytes_flow_between_the_two_computers_and_the_closed_tunnel_is_reported() {
        use crate::{gateway, Hub};
        use axum::{routing::post, Json, Router};
        use std::sync::{Arc, Mutex};
        use tokio_tungstenite::tungstenite::{client::IntoClientRequest, Message as M};

        let python = Router::new().route(
            "/_tico/screen/v1/authorize",
            post(|Json(body): Json<Value>| async move {
                if body["kind"] == "exit_link" && body["authorization"] == "Bearer laptop-token" {
                    Ok(Json(json!({"allowed": true, "runner_id": "laptop"})))
                } else {
                    Err(StatusCode::FORBIDDEN)
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let python_url = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move { axum::serve(listener, python).await.unwrap() });
        let app = App {
            hub: Arc::new(Mutex::new(Hub::new())),
            key: Arc::new("k".repeat(32)),
            python: Arc::new(python_url),
            http: crate::tls::http_builder().build().unwrap(),
            proxy: crate::tls::http_builder().build().unwrap(),
            trusted_proxies: Arc::new(gateway::trusted_proxies("127.0.0.1/32").unwrap()),
            client_ip_header: gateway::ClientIpHeader::XForwardedFor,
        };
        app.hub.lock().unwrap().lease = Some(("test-lease".into(), Instant::now()));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let relay = format!("ws://{}", listener.local_addr().unwrap());
        let control = Router::new()
            .route("/control/v1/command", post(crate::command))
            .with_state(app.clone());
        let router = gateway::routes(app.clone())
            .merge(control)
            .into_make_service_with_connect_info::<std::net::SocketAddr>();
        tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });

        let link_url = format!("{relay}/api/v2/runners/me/browser-exit/ws");
        assert!(tokio_tungstenite::connect_async(link_url.clone())
            .await
            .is_err());
        let mut request = link_url.into_client_request().unwrap();
        request
            .headers_mut()
            .insert("authorization", "Bearer laptop-token".parse().unwrap());
        let (mut link, _) = tokio_tungstenite::connect_async(request).await.unwrap();
        for _ in 0..100 {
            if app.hub.lock().unwrap().exits.links.contains_key("laptop") {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let answer = {
            let mut hub = app.hub.lock().unwrap();
            super::grant(&app, &mut hub.exits, json!(grant("t1", "ops", 1, 0))).unwrap()
        };
        let ticket = answer["ticket"].as_str().unwrap().to_owned();
        let mut hello = None;
        let open = loop {
            match link.next().await.unwrap().unwrap() {
                M::Text(text) => {
                    let message = serde_json::from_str::<Value>(&text).unwrap();
                    if message["op"] == "hello" {
                        hello = Some(message);
                        continue;
                    }
                    break message;
                }
                _ => continue,
            }
        };
        // The link came from loopback, a trusted proxy here with no X-Forwarded-For: that is the address it saw.
        assert_eq!(hello.unwrap()["seen"], json!(["127.0.0.1"]));
        let seen_url = format!(
            "http{}/api/v2/runners/me/browser-exit/seen",
            relay.trim_start_matches("ws")
        );
        let http = crate::tls::http_builder().build().unwrap();
        let refused = http.get(&seen_url).send().await.unwrap();
        assert_eq!(refused.status(), StatusCode::FORBIDDEN);
        let answer: Value = http
            .get(&seen_url)
            .bearer_auth("laptop-token")
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(answer, json!({"seen": "127.0.0.1"}));
        let exit_url = format!(
            "{relay}/api/v2/runners/me/browser-exit/tunnels/t1/exit?ticket={}",
            open["ticket"].as_str().unwrap()
        );
        let (mut exit, _) = tokio_tungstenite::connect_async(exit_url).await.unwrap();
        exit.send(M::Text(r#"{"ok":true}"#.into())).await.unwrap();
        let client_url =
            format!("{relay}/api/v2/runners/me/browser-exit/tunnels/t1/ws?ticket={ticket}");
        let (mut client, _) = tokio_tungstenite::connect_async(client_url.clone())
            .await
            .unwrap();
        assert_eq!(
            client.next().await.unwrap().unwrap(),
            M::Text(r#"{"ok":true}"#.into())
        );
        client
            .send(M::Binary(b"hello".to_vec().into()))
            .await
            .unwrap();
        assert_eq!(
            exit.next().await.unwrap().unwrap(),
            M::Binary(b"hello".to_vec().into())
        );
        exit.send(M::Binary(b"world!".to_vec().into()))
            .await
            .unwrap();
        assert_eq!(
            client.next().await.unwrap().unwrap(),
            M::Binary(b"world!".to_vec().into())
        );
        // The ticket was used: nobody else joins.
        assert!(tokio_tungstenite::connect_async(client_url).await.is_err());
        client.send(M::Close(None)).await.unwrap();
        for _ in 0..200 {
            if app.hub.lock().unwrap().exits.tunnels.is_empty() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let rows = app.hub.lock().unwrap().exits.usage_batch().unwrap().rows;
        assert_eq!(
            (
                rows[0].bytes,
                rows[0].tunnels,
                rows[0].host.as_str(),
                rows[0].bot.as_str()
            ),
            (11, 1, "www.acme.example", "ops")
        );

        let control_url = format!("{}/control/v1/command", relay.replacen("ws:", "http:", 1));
        app.hub.lock().unwrap().lease = Some(("test-lease".into(), Instant::now()));
        let command = |sequence: u64, mut body: Value| {
            body["sequence"] = json!(sequence);
            body["lease"] = json!("test-lease");
            http.post(&control_url)
                .bearer_auth(app.key.as_str())
                .json(&body)
                .send()
        };
        let model = |id| {
            json!({"op": "exit_grant", "grant": {
                "kind": "model", "id": id, "runner_id": "server", "exit": "laptop",
                "attempt_id": "attempt", "owner": "owner", "plan": "plan", "revision": 2,
                "generation": 1, "provider": "claude"
            }})
        };
        let offline = command(1, model("offline")).await.unwrap();
        assert_eq!(offline.status(), StatusCode::CONFLICT);
        assert_eq!(
            offline.json::<Value>().await.unwrap()["error"],
            "model_exit_offline"
        );

        let mut request = format!("{relay}/api/v2/runners/me/browser-exit/ws")
            .into_client_request()
            .unwrap();
        request
            .headers_mut()
            .insert("authorization", "Bearer laptop-token".parse().unwrap());
        request
            .headers_mut()
            .insert("x-tico-exit-kind", "model".parse().unwrap());
        let (mut model_link, _) = tokio_tungstenite::connect_async(request).await.unwrap();
        tokio::time::timeout(Duration::from_secs(2), async {
            while !app
                .hub
                .lock()
                .unwrap()
                .exits
                .model_links
                .contains_key("laptop")
            {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();

        let grant = command(2, model("active"))
            .await
            .unwrap()
            .error_for_status()
            .unwrap()
            .json::<Value>()
            .await
            .unwrap();
        let opened = loop {
            if let M::Text(text) = model_link.next().await.unwrap().unwrap() {
                let frame: Value = serde_json::from_str(&text).unwrap();
                if frame["op"] == "open" {
                    break frame;
                }
            }
        };
        assert_eq!(opened["kind"], "model");
        assert_eq!(opened["id"], "active");
        let redeem = |runner, ticket: &Value| {
            json!({
                "op": "exit_redeem", "id": "active", "runner_id": runner, "ticket": ticket
            })
        };
        for (runner, ticket) in [("server", &opened["ticket"]), ("laptop", &grant["ticket"])] {
            let refused = command(3, redeem(runner, ticket)).await.unwrap();
            assert_eq!(refused.status(), StatusCode::FORBIDDEN);
        }
        let redemption = redeem("laptop", &opened["ticket"]);
        let reply = command(4, redemption.clone())
            .await
            .unwrap()
            .error_for_status()
            .unwrap()
            .json::<Value>()
            .await
            .unwrap();
        assert_eq!(reply["binding"]["attempt_id"], "attempt");
        assert_eq!(reply["binding"]["revision"], 2);
        for seq in [4, 5] {
            assert_eq!(
                command(seq, redemption.clone()).await.unwrap().status(),
                StatusCode::CONFLICT
            );
        }
        let base = format!("{relay}/api/v2/runners/me/browser-exit/tunnels/active");
        let (mut model_exit, _) = tokio_tungstenite::connect_async(format!(
            "{base}/exit?ticket={}",
            opened["ticket"].as_str().unwrap()
        ))
        .await
        .unwrap();
        let (mut model_bot, _) = tokio_tungstenite::connect_async(format!(
            "{base}/ws?ticket={}",
            grant["ticket"].as_str().unwrap()
        ))
        .await
        .unwrap();

        let mut off = policy(2, &[], 0);
        off.sharing = false;
        assert_eq!(
            app.hub
                .lock()
                .unwrap()
                .exits
                .set_policy("laptop", off)
                .unwrap(),
            0
        );
        model_exit
            .send(M::Binary(b"model-response".to_vec().into()))
            .await
            .unwrap();
        assert_eq!(
            model_bot.next().await.unwrap().unwrap().into_data(),
            b"model-response"[..]
        );
        assert_eq!(app.hub.lock().unwrap().exits.backlog(), 1); // Only the browser tunnel's row.

        command(6, model("pending"))
            .await
            .unwrap()
            .error_for_status()
            .unwrap();
        let fence = command(
            7,
            json!({"op": "model_exit_generations", "generations": {"owner": 2}}),
        )
        .await
        .unwrap()
        .json::<Value>()
        .await
        .unwrap();
        assert_eq!(fence["closed"], 2);
        let frame = model_bot.next().await.unwrap().unwrap();
        assert!(matches!(frame, M::Close(Some(frame)) if frame.reason == "model_exit_stale"));
        let stale = command(8, model("stale")).await.unwrap();
        assert_eq!(stale.status(), StatusCode::CONFLICT);
        assert_eq!(
            stale.json::<Value>().await.unwrap()["error"],
            "model_exit_stale"
        );
    }

    #[test]
    fn a_tunnels_key_takes_its_row_at_its_first_count() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits
            .set_policy("laptop", policy(1, &["ops"], 10_000))
            .unwrap();
        exits.admit(&grant("a", "ops", 1, 0)).unwrap();
        exits.spend("a", 100).unwrap();
        // Not flushed yet, but the key holds its row, so a later key cannot take the last one ahead of it.
        assert_eq!(exits.usage.len(), 1);
        exits.spend("a", 1).unwrap();
        assert_eq!(exits.usage.len(), 1);
        assert_eq!(exits.usage_batch().unwrap().rows[0].bytes, 101);
    }

    #[test]
    fn the_first_count_on_a_new_day_moves_every_open_tunnels_earlier_counts_first() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits
            .set_policy("laptop", policy(1, &["ops"], 10_000))
            .unwrap();
        exits.admit(&grant("a", "ops", 1, 0)).unwrap();
        let mut docs = grant("b", "ops", 1, 0);
        docs.host = "docs.acme.example".into();
        exits.admit(&docs).unwrap();
        exits.spend("a", 5).unwrap();
        exits.spend("b", 7).unwrap();
        exits.day = Some("2026-11-02".into());
        exits.close("a", Close::new(1000, ""));
        // b has done nothing on the new day; its bytes from the day before are already in the totals.
        let mut totals: Vec<(u64, u64)> = exits.usage.values().copied().collect();
        totals.sort();
        assert_eq!(totals, vec![(0, 1), (5, 0), (7, 0)]);
    }

    #[test]
    fn an_admit_sees_the_keys_open_tunnels_counted_on_earlier_days() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits
            .set_policy("laptop", policy(1, &["ops"], 10_000))
            .unwrap();
        exits.admit(&grant("a", "ops", 1, 0)).unwrap();
        exits.spend("a", 5).unwrap();
        exits.day = Some("2026-11-02".into());
        exits.admit(&grant("b", "ops", 1, 0)).unwrap();
        // Tunnel a is still open; its bytes from the day before are in the totals the row limit counts.
        assert_eq!(
            exits.usage.values().copied().collect::<Vec<_>>(),
            vec![(5, 0)]
        );
    }

    #[test]
    fn a_closed_tunnel_is_in_the_day_totals_before_its_slot_is_released() {
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits
            .set_policy("laptop", policy(1, &["ops"], 10_000))
            .unwrap();
        exits.admit(&grant("a", "ops", 1, 0)).unwrap();
        exits.spend("a", 5).unwrap();
        exits.close("a", Close::new(1000, ""));
        // Its task has not released the slot yet; admission already sees the row (else a new key could pass the
        // usage-row limit and later lose its counts).
        assert_eq!(
            exits.usage.values().copied().collect::<Vec<_>>(),
            vec![(5, 1)]
        );
    }

    /// Tunnels on two hosts and two bots, one whose bytes and close fall across UTC midnight: the batch has each
    /// (exit, runner, bot, host, day) key's bytes and tunnels, the day they moved on, in key order, and a tunnel open
    /// across the export counts into the next batch.
    #[test]
    fn a_batch_across_midnight_has_each_key_and_day_as_before() {
        let row = |bot: &str, host: &str, day: &str, bytes: u64, tunnels: u64| UsageRow {
            exit: "laptop".into(),
            runner_id: "bot-computer".into(),
            bot: bot.into(),
            host: host.into(),
            day: day.into(),
            bytes,
            tunnels,
        };
        let mut exits = exits();
        let _opens = exits.connect_link("laptop");
        exits
            .set_policy("laptop", policy(1, &["ops", "sales"], 10_000))
            .unwrap();
        exits.admit(&grant("a", "ops", 1, 0)).unwrap();
        let mut docs = grant("b", "ops", 1, 0);
        docs.host = "docs.acme.example".into();
        exits.admit(&docs).unwrap();
        let mut sales = grant("s", "sales", 1, 0);
        sales.policy = policy(1, &["ops", "sales"], 10_000);
        exits.admit(&sales).unwrap();
        exits.spend("a", 100).unwrap();
        exits.spend("b", 10).unwrap();
        exits.spend("s", 1).unwrap();
        exits.day = Some("2026-11-02".into());
        exits.spend("a", 1000).unwrap();
        exits.spend("s", 2).unwrap();
        exits.close("b", Close::new(1000, ""));
        let first = exits.usage_batch().unwrap();
        assert_eq!(
            first.rows,
            [
                row("ops", "docs.acme.example", "2026-11-01", 10, 0),
                row("ops", "docs.acme.example", "2026-11-02", 0, 1),
                row("ops", "www.acme.example", "2026-11-01", 100, 0),
                row("ops", "www.acme.example", "2026-11-02", 1000, 0),
                row("sales", "www.acme.example", "2026-11-01", 1, 0),
                row("sales", "www.acme.example", "2026-11-02", 2, 0),
            ]
        );
        exits.acknowledge(std::slice::from_ref(&first.id));
        exits.spend("a", 5).unwrap();
        assert_eq!(
            exits.usage_batch().unwrap().rows,
            [row("ops", "www.acme.example", "2026-11-02", 5, 0)]
        );
    }

    #[tokio::test]
    async fn exit_link_rejects_after_auth_when_lease_lost_stopping_or_sharing_revoked() {
        use crate::{gateway, Hub};
        use axum::{routing::post, Json, Router};
        use std::sync::{Arc, Mutex};
        use tokio_tungstenite::tungstenite::{client::IntoClientRequest, Message as M};

        // Python's authorize endpoint always says "allowed" to simulate the TOCTOU window where
        // lease loss, relay stop, or sharing revocation lands after Python authorized the link.
        let python = Router::new().route(
            "/_tico/screen/v1/authorize",
            post(|Json(body): Json<Value>| async move {
                if body["kind"] == "exit_link" && body["authorization"] == "Bearer laptop-token" {
                    Ok(Json(json!({"allowed": true, "runner_id": "laptop"})))
                } else {
                    Err(StatusCode::FORBIDDEN)
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let python_url = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move { axum::serve(listener, python).await.unwrap() });

        let app = App {
            hub: Arc::new(Mutex::new(Hub::new())),
            key: Arc::new("k".repeat(32)),
            python: Arc::new(python_url),
            http: crate::tls::http_builder().build().unwrap(),
            proxy: crate::tls::http_builder().build().unwrap(),
            trusted_proxies: Arc::new(gateway::trusted_proxies("127.0.0.1/32").unwrap()),
            client_ip_header: gateway::ClientIpHeader::XForwardedFor,
        };
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let relay = format!("ws://{}", listener.local_addr().unwrap());
        let router = gateway::routes(app.clone())
            .into_make_service_with_connect_info::<std::net::SocketAddr>();
        tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });

        let connect = |kind: &str| {
            let mut request = format!("{relay}/api/v2/runners/me/browser-exit/ws")
                .into_client_request()
                .unwrap();
            request
                .headers_mut()
                .insert("authorization", "Bearer laptop-token".parse().unwrap());
            request
                .headers_mut()
                .insert("x-tico-exit-kind", kind.parse().unwrap());
            tokio_tungstenite::connect_async(request)
        };
        let next_close = |mut ws: tokio_tungstenite::WebSocketStream<
            tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>,
        >| async move {
            loop {
                match tokio::time::timeout(Duration::from_secs(2), ws.next())
                    .await
                    .unwrap()
                    .unwrap()
                    .unwrap()
                {
                    M::Text(_) => continue, // hello frame
                    M::Close(Some(frame)) => break u16::from(frame.code),
                    other => panic!("expected close frame, got {other:?}"),
                }
            }
        };

        // 1. No active lease: both browser and model links close with 1012 and are not inserted.
        let (ws, _) = connect("browser").await.unwrap();
        assert_eq!(next_close(ws).await, 1012u16);
        assert!(!app.hub.lock().unwrap().exits.links.contains_key("laptop"));

        let (ws, _) = connect("model").await.unwrap();
        assert_eq!(next_close(ws).await, 1012u16);
        assert!(!app
            .hub
            .lock()
            .unwrap()
            .exits
            .model_links
            .contains_key("laptop"));

        // 2. Active lease, but relay is stopping: closes with 1012 and does not insert.
        {
            let mut hub = app.hub.lock().unwrap();
            hub.lease = Some(("lease-1".into(), Instant::now()));
            hub.stopping = true;
        }
        let (ws, _) = connect("browser").await.unwrap();
        assert_eq!(next_close(ws).await, 1012u16);
        assert!(!app.hub.lock().unwrap().exits.links.contains_key("laptop"));

        // 3. Active non-stopping lease, but browser sharing policy turned off: browser closes 4403.
        {
            let mut hub = app.hub.lock().unwrap();
            hub.stopping = false;
            let mut off = policy(1, &[], 0);
            off.sharing = false;
            hub.exits.set_policy("laptop", off).unwrap();
        }
        let (ws, _) = connect("browser").await.unwrap();
        assert_eq!(next_close(ws).await, 4403u16);
        assert!(!app.hub.lock().unwrap().exits.links.contains_key("laptop"));

        // 4. Model links are independent of browser sharing policy and are admitted while lease is active.
        let (_ws, _) = connect("model").await.unwrap();
        tokio::time::timeout(Duration::from_secs(2), async {
            while !app
                .hub
                .lock()
                .unwrap()
                .exits
                .model_links
                .contains_key("laptop")
            {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
    }

    /// A link is admitted only under the lease Python authorized it under, never once the process is shutting down
    /// (latched: a new lease during the drain does not reopen it), and a lease past its time counts as none. A
    /// browser link with no policy cached yet (a cold cache) is admitted: Python's answer under this lease is the
    /// current word, and a later `sharing: false` push closes the link.
    #[tokio::test]
    async fn exit_link_is_bound_to_its_authorizing_lease_and_refused_while_shutting_down() {
        use crate::{gateway, Hub, LEASE};
        use axum::{extract::State as S, routing::post, Json, Router};
        use std::sync::atomic::{AtomicBool, Ordering};
        use std::sync::{Arc, Mutex};
        use tokio_tungstenite::tungstenite::{client::IntoClientRequest, Message as M};

        let hub = Arc::new(Mutex::new(Hub::new()));
        // While `replace` is set, Python starts a new lease (as `start` does) before it answers the authorize call.
        let replace = Arc::new(AtomicBool::new(false));
        let python = Router::new()
            .route(
                "/_tico/screen/v1/authorize",
                post(
                    |S((hub, replace)): S<(Arc<Mutex<Hub>>, Arc<AtomicBool>)>,
                     Json(body): Json<Value>| async move {
                        if replace.load(Ordering::SeqCst) {
                            let mut hub = hub.lock().unwrap();
                            hub.close_all(Close::new(1012, "server restarted"));
                            hub.exits.restart(Close::new(1012, "server restarted"));
                            hub.lease = Some((crate::id(), Instant::now()));
                        }
                        if body["kind"] == "exit_link"
                            && body["authorization"] == "Bearer laptop-token"
                        {
                            Ok(Json(json!({"allowed": true, "runner_id": "laptop"})))
                        } else {
                            Err(StatusCode::FORBIDDEN)
                        }
                    },
                ),
            )
            .with_state((hub.clone(), replace.clone()));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let python_url = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move { axum::serve(listener, python).await.unwrap() });

        let app = App {
            hub: hub.clone(),
            key: Arc::new("k".repeat(32)),
            python: Arc::new(python_url),
            http: crate::tls::http_builder().build().unwrap(),
            proxy: crate::tls::http_builder().build().unwrap(),
            trusted_proxies: Arc::new(gateway::trusted_proxies("127.0.0.1/32").unwrap()),
            client_ip_header: gateway::ClientIpHeader::XForwardedFor,
        };
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let relay = format!("ws://{}", listener.local_addr().unwrap());
        let router = gateway::routes(app.clone())
            .into_make_service_with_connect_info::<std::net::SocketAddr>();
        tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });

        let connect = |kind: &str| {
            let mut request = format!("{relay}/api/v2/runners/me/browser-exit/ws")
                .into_client_request()
                .unwrap();
            request
                .headers_mut()
                .insert("authorization", "Bearer laptop-token".parse().unwrap());
            request
                .headers_mut()
                .insert("x-tico-exit-kind", kind.parse().unwrap());
            tokio_tungstenite::connect_async(request)
        };
        let next_close = |mut ws: tokio_tungstenite::WebSocketStream<
            tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>,
        >| async move {
            loop {
                match tokio::time::timeout(Duration::from_secs(2), ws.next())
                    .await
                    .unwrap()
                    .unwrap()
                    .unwrap()
                {
                    M::Text(_) => continue, // hello frame
                    M::Close(Some(frame)) => break u16::from(frame.code),
                    other => panic!("expected close frame, got {other:?}"),
                }
            }
        };
        let linked = |model: bool| {
            let hub = hub.lock().unwrap();
            if model {
                hub.exits.model_links.contains_key("laptop")
            } else {
                hub.exits.links.contains_key("laptop")
            }
        };
        let admitted = |model: bool| async move {
            tokio::time::timeout(Duration::from_secs(2), async {
                while !linked(model) {
                    tokio::task::yield_now().await;
                }
            })
            .await
            .unwrap();
        };

        // 1. A lease that is present but past its time is swept: both kinds close 1012.
        hub.lock().unwrap().lease = Some((
            "old-lease".into(),
            Instant::now().checked_sub(LEASE * 2).unwrap(),
        ));
        for kind in ["browser", "model"] {
            let (ws, _) = connect(kind).await.unwrap();
            assert_eq!(next_close(ws).await, 1012u16, "{kind}");
            assert!(!linked(kind == "model"), "{kind}");
        }

        // 2. A live lease with no policy cached for the exit (a cold cache): the browser link is admitted.
        hub.lock().unwrap().lease = Some(("lease-1".into(), Instant::now()));
        let (_browser, _) = connect("browser").await.unwrap();
        admitted(false).await;

        // 3. Python starts a new lease while it authorizes: the answer belongs to the old one, so both kinds close.
        replace.store(true, Ordering::SeqCst);
        for kind in ["browser", "model"] {
            let (ws, _) = connect(kind).await.unwrap();
            assert_eq!(next_close(ws).await, 1012u16, "{kind}");
            assert!(!linked(kind == "model"), "{kind}");
        }
        replace.store(false, Ordering::SeqCst);

        // 4. The process starts shutting down; Python starts a fresh lease during the drain. Still refused.
        hub.lock().unwrap().shut_down();
        {
            let mut hub = hub.lock().unwrap();
            hub.stopping = false;
            hub.lease = Some(("lease-2".into(), Instant::now()));
        }
        for kind in ["browser", "model"] {
            let (ws, _) = connect(kind).await.unwrap();
            assert_eq!(next_close(ws).await, 1012u16, "{kind}");
            assert!(!linked(kind == "model"), "{kind}");
        }
    }
}
