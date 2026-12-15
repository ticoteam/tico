// The calendar's arithmetic: which days a view shows, its steps, its words, and where a thing sits in the hours.
// Pure functions on local days ("2026-11-18"), so tests need no clock and no server.
import type { CalendarOccurrence } from '@/api/schema';

export type CalView = 'day' | '3day' | 'week' | 'month' | 'list';
export const VIEWS: readonly CalView[] = ['day', '3day', 'week', 'month', 'list'];

/** A meeting is solid, a due date outlined, a routine's run dashed (cal.css .km-m / -d / -r). */
export type Mark = 'm' | 'd' | 'r';
export const markOf = (o: Pick<CalendarOccurrence, 'kind'>): Mark => (o.kind === 'run' ? 'r' : o.kind === 'event' ? 'm' : 'd');

const DAY_RE = /^(\d{4})-(\d{2})-(\d{2})$/;

export const dayKey = (d: Date) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

export function parseDay(s: string | undefined | null): Date | null {
  const m = DAY_RE.exec(s ?? '');
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return dayKey(d) === s ? d : null;
}

export const addDays = (d: Date, n: number) => new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);
const startOfWeek = (d: Date) => addDays(d, -d.getDay());

/** The days a view draws: [from, to) as local midnights, and for Month how many weeks. */
export interface Range {
  from: Date;
  to: Date;
  days: Date[];
  weeks: number;
}

export function rangeOf(view: CalView, day: Date): Range {
  let from: Date;
  let n: number;
  if (view === 'day') [from, n] = [day, 1];
  else if (view === '3day') [from, n] = [day, 3];
  else if (view === 'week' || view === 'list') [from, n] = [startOfWeek(day), 7];
  else {
    const first = new Date(day.getFullYear(), day.getMonth(), 1);
    from = startOfWeek(first);
    const last = new Date(day.getFullYear(), day.getMonth() + 1, 0).getDate();
    n = Math.ceil((first.getDay() + last) / 7) * 7;
  }
  const days = Array.from({ length: n }, (_, i) => addDays(from, i));
  return { from, to: addDays(from, n), days, weeks: Math.ceil(n / 7) };
}

/** The days on screen: all of them, or Monday to Friday. A day that was asked for by name always shows. */
export const daysShown = (view: CalView, days: readonly Date[], weekends: boolean): Date[] =>
  weekends || view === 'day' || view === '3day' ? [...days] : days.filter((d) => d.getDay() % 6 !== 0);

/** One step back or on: a day, three days, a week, a month (to its first), a week of the list. */
export function step(view: CalView, day: Date, dir: -1 | 1): Date {
  if (view === 'day') return addDays(day, dir);
  if (view === '3day') return addDays(day, 3 * dir);
  if (view === 'month') return new Date(day.getFullYear(), day.getMonth() + dir, 1);
  return addDays(day, 7 * dir);
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const LONG_MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
export const DOW = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

/** "Nov 18" */
export const md = (d: Date) => `${MONTHS[d.getMonth()]} ${d.getDate()}`;
/** "Wed, Nov 18" */
export const dl = (d: Date) => `${DOW[d.getDay()]}, ${md(d)}`;

/** The range in the head: "Nov 15 to Nov 21" (a week or three days), "November 2026", "Wed, Nov 18". `short`, for a
    phone, says the month once: "Nov 15 to 21", "Nov 2026". */
export function rangeWords(view: CalView, day: Date, weekends = true, short = false): string {
  if (view === 'day') return dl(day);
  if (view === 'month') return `${(short ? MONTHS : LONG_MONTHS)[day.getMonth()]} ${day.getFullYear()}`;
  const days = daysShown(view, rangeOf(view, day).days, weekends);
  const [from, to] = [days[0] as Date, days.at(-1) as Date];
  return `${md(from)} to ${short && from.getMonth() === to.getMonth() ? to.getDate() : md(to)}`;
}

/** "Today", "Tomorrow", "Yesterday", else "Wed, Nov 18". */
export function dayName(d: Date, today: Date): string {
  const off = Math.round(
    (Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()) - Date.UTC(today.getFullYear(), today.getMonth(), today.getDate())) / 86_400_000,
  );
  return off === 0 ? 'Today' : off === 1 ? 'Tomorrow' : off === -1 ? 'Yesterday' : dl(d);
}

/** Minutes after local midnight: 630 is 10:30 AM. */
export const minutes = (d: Date) => d.getHours() * 60 + d.getMinutes();

/** "10:30 AM" */
export const clock = (m: number) => `${((Math.floor(m / 60) + 11) % 12) + 1}:${String(m % 60).padStart(2, '0')} ${m % 1440 < 720 ? 'AM' : 'PM'}`;
/** "10 AM", for the hours down the side. */
export const hourWord = (h: number) => `${((h + 11) % 12) + 1} ${h < 12 ? 'AM' : 'PM'}`;
/** "45m", "1h", "1h 15m" */
export function lengthWords(mins: number): string {
  const n = Math.max(0, Math.round(mins));
  return n >= 60 ? `${Math.floor(n / 60)}h${n % 60 ? ` ${n % 60}m` : ''}` : `${n}m`;
}
/** A running call: "4:12", or "1:04:12". */
export function running(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const mm = String(Math.floor((s % 3600) / 60)).padStart(h ? 2 : 1, '0');
  return `${h ? `${h}:` : ''}${mm}:${String(s % 60).padStart(2, '0')}`;
}

/** An occurrence as the grid needs it, on one day. */
export interface Placed<O extends CalendarOccurrence = CalendarOccurrence> {
  o: O;
  /** Minutes after this day's midnight; an all-day thing has none. */
  s: number | null;
  e: number | null;
}

/** What falls on `day`: all-day things by date, timed things clipped to the day. */
export function onDay<O extends CalendarOccurrence>(list: readonly O[], day: Date): Placed<O>[] {
  const lo = day.getTime();
  const hi = addDays(day, 1).getTime();
  const key = dayKey(day);
  const out: Placed<O>[] = [];
  for (const o of list) {
    if (o.all_day) {
      const from = o.start.slice(0, 10);
      const to = o.end ? o.end.slice(0, 10) : from;
      if (from <= key && (key < to || key === from)) out.push({ o, s: null, e: null });
      continue;
    }
    const a = new Date(o.start).getTime();
    const b = o.end ? new Date(o.end).getTime() : a;
    if (b < lo || a >= hi || (b === lo && a < lo)) continue;
    const s = a <= lo ? 0 : minutes(new Date(a));
    const e = b >= hi ? 1440 : minutes(new Date(b));
    out.push({ o, s, e: o.end ? Math.max(e, s) : null });
  }
  return out.sort((x, y) => (x.s ?? -1) - (y.s ?? -1));
}

/** A timed thing in a day's column: it stands in column `col` of `of`, and is `span` of them wide. */
export interface Block<O extends CalendarOccurrence = CalendarOccurrence> {
  p: Placed<O>;
  s: number;
  e: number;
  col: number;
  span: number;
  of: number;
}

/** The least time a block takes up, so a moment or a five minute call is still tall enough to read and to press. */
export const LEAST = 26;

/** What did not fit side by side in a stretch of the day: how many, from when to when. */
export interface Rest {
  s: number;
  e: number;
  n: number;
}

const meets = (a: { s: number; e: number }, b: { s: number; e: number }) => a.s < b.e && b.s < a.e;

/** Things that overlap share the width as columns and never cover each other; one with nothing to its right widens.
    Past `most` columns the last one holds how many more there are: meetings keep their place before agents' runs. */
export function place<O extends CalendarOccurrence>(evs: readonly Placed<O>[], most = Infinity): { blocks: Block<O>[]; rest: Rest[] } {
  const list = evs
    .filter((p) => p.s != null)
    .map((p): Block<O> => ({ p, s: p.s as number, e: Math.max(p.e ?? 0, (p.s as number) + LEAST), col: 0, span: 1, of: 1 }))
    .sort((a, b) => a.s - b.s || b.e - a.e);
  const blocks: Block<O>[] = [];
  const rest: Rest[] = [];
  let group: Block<O>[] = [];
  let end = -1;
  const columns = (from: readonly Block<O>[], room: number) => {
    const cols: Block<O>[][] = [];
    const over: Block<O>[] = [];
    for (const b of from) {
      let c = cols.findIndex((col) => !col.some((x) => meets(x, b)));
      if (c < 0 && cols.length < room) c = cols.push([]) - 1;
      if (c < 0) over.push(b);
      else {
        (cols[c] as Block<O>[]).push(b);
        b.col = c;
      }
    }
    return { cols, over };
  };
  const flush = () => {
    let { cols, over } = columns(group, most);
    let of = cols.length;
    if (over.length) {
      const first = (b: Block<O>) => (b.p.o.kind === 'run' ? 1 : 0);
      ({ cols, over } = columns([...group].sort((a, b) => first(a) - first(b)), most - 1));
      of = cols.length + 1;
      over.sort((a, b) => a.s - b.s);
      for (const b of over) {
        const last = rest.at(-1);
        if (last && b.s < last.e) {
          last.n += 1;
          last.e = Math.max(last.e, b.e);
        } else rest.push({ s: b.s, e: b.e, n: 1 });
      }
    }
    for (const col of cols)
      for (const b of col) {
        while (b.col + b.span < cols.length && !(cols[b.col + b.span] as Block<O>[]).some((x) => meets(x, b))) b.span += 1;
        b.of = of;
        blocks.push(b);
      }
    group = [];
  };
  for (const b of list) {
    if (b.s >= end) flush();
    group.push(b);
    end = Math.max(end, b.e);
  }
  flush();
  return { blocks: blocks.sort((a, b) => a.s - b.s || a.col - b.col), rest };
}

/** "12 min in": how long a call that is on has run. */
export const minIn = (start: Date, now: Date) => `${Math.max(0, Math.round((now.getTime() - start.getTime()) / 60_000))} min in`;

/** A meeting's summary was written: the server sends lines, or one text. */
export const hasSummary = (summary: unknown) => (Array.isArray(summary) ? summary.length > 0 : !!summary);

/** On now: a meeting whose time holds `now`. */
export const isLive = (o: CalendarOccurrence, now: Date) => o.kind === 'event' && !o.all_day && new Date(o.start) <= now && now < new Date(o.end);

/** Over: it ended before now (all day: its day is before today). */
export function isPast(o: CalendarOccurrence, now: Date): boolean {
  if (o.all_day) return (o.end || o.start).slice(0, 10) <= dayKey(now) && o.start.slice(0, 10) < dayKey(now);
  return new Date(o.end || o.start) <= now;
}

/** A moment, not a span: a matter's date at a time (its start is its end). */
export const isInstant = (o: Pick<CalendarOccurrence, 'all_day' | 'start' | 'end'>) => !o.all_day && !!o.end && new Date(o.end).getTime() === new Date(o.start).getTime();

/** "Seed box pricing, Wed, Nov 18, 10:30 AM to 11:15 AM"; a moment has no "to". */
export function tip(o: CalendarOccurrence): string {
  const a = new Date(o.start);
  if (o.all_day) return `${o.title}, ${dl(parseDay(o.start.slice(0, 10)) ?? a)}`;
  return `${o.title}, ${dl(a)}, ${clock(minutes(a))}${o.end && !isInstant(o) ? ` to ${clock(minutes(new Date(o.end)))}` : ''}`;
}

/** What the panel names the kind. A matter's not before is never called a due date. */
export function kindWords(o: CalendarOccurrence): string {
  if (o.kind === 'run') return 'Routine';
  if (o.bound === 'not_before') return 'Not before';
  if (o.kind === 'due') return 'Due date';
  if (o.kind === 'away') return 'Away';
  if (o.meeting_url) return /meet\.google\.com/.test(o.meeting_url) ? 'Google Meet' : 'Video call';
  return o.links.meeting ? 'Voice call' : 'Event';
}

/** How to join a meeting: a Tico call by its id, or another app's link in a new tab. Null when it has neither. */
export type JoinWay = { call: string } | { url: string };
export function joinOf(o: CalendarOccurrence): JoinWay | null {
  const inApp = /\/call\/([0-9a-f-]{32,36})(?:[/?#]|$)/i.exec(o.meeting_url ?? '');
  if (inApp) return { call: inApp[1] as string };
  if (o.meeting_url) return { url: o.meeting_url };
  // A Tico call's event is named by the call's id without its dashes (backend/modules/channels/calls/calls.py).
  const hex = o.can.join && o.home === 'tico' ? /^[0-9a-f]{32}$/i.exec(o.event_id ?? '') : null;
  if (hex) {
    const h = hex[0];
    return { call: `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}` };
  }
  return null;
}

/** The parts of a call a thread's header and card read (a Call, or a thread's call list row). */
export interface CallSeen {
  state: 'scheduled' | 'live' | 'ending' | 'ended';
  provider: 'tico' | 'google_meet';
  status_source: 'google' | 'recorder' | null;
  live_count: number;
  participants?: readonly { actor: string; in_call: boolean; joined_at: string; left_at: string | null; removed_at: string | null }[];
  bots?: readonly string[];
}

/** A Google Meet nothing reports on: Tico cannot know who is in it. */
const blind = (c: CallSeen) => c.provider === 'google_meet' && !c.status_source;
const stayed = (p: NonNullable<CallSeen['participants']>[number]) => !!p.joined_at && !p.left_at && !p.removed_at;

/** Who is in it now: the status source's count while there is one, else who joined and its agents (thread-call.ts callCount). */
export function callCount(c: CallSeen): number {
  if (blind(c)) return 0;
  if (c.status_source) return c.live_count || 0;
  return (c.participants ?? []).filter(stayed).length + (c.state === 'live' ? (c.bots ?? []).length : 0);
}

/** The faces on a live call's card: who the status source sees, else who joined. */
export function callFaces(c: CallSeen): string[] {
  if (blind(c)) return [];
  return (c.participants ?? []).filter((p) => (c.status_source ? p.in_call : stayed(p))).map((p) => p.actor);
}

/** When a booked call is: "2:30 PM" today, "Thu, Nov 19, 2:30 PM" another day. */
export function callWhen(at: string | null | undefined, now: Date): string {
  if (!at) return '';
  const d = new Date(at);
  const t = clock(minutes(d));
  return dayKey(d) === dayKey(now) ? t : `${dl(d)}, ${t}`;
}

/** How long a call was: "45s", "23m", "1h 5m". */
export const callLength = (s: number | null | undefined): string => (s == null ? '' : s < 60 ? `${Math.max(0, Math.round(s))}s` : lengthWords(s / 60));

/** The `panel` search value: `event:<occurrence id>`, `meeting:<meeting id>`, `rules:<endpoint slug>`, or `rules` for
    the first endpoint there is. */
export type PanelRef = { kind: 'event' | 'meeting' | 'rules'; id: string };
export function panelOf(value: string | undefined): PanelRef | null {
  if (value === 'rules') return { kind: 'rules', id: '' };
  const m = /^(event|meeting|rules):(.+)$/.exec(value ?? '');
  return m ? { kind: m[1] as PanelRef['kind'], id: m[2] as string } : null;
}

/** List's filter (cal-merge.js filterMenu): which meetings, what they kept, and more kinds than meetings. */
export const REVIEWS = ['pending', 'dismissed', 'shared'] as const;
export const HAS = ['summary', 'recording', 'tasks'] as const;
export type Has = (typeof HAS)[number];

/** What the Filter turns off and on. Time away always shows: it is why a person cannot be booked. */
export const TYPES = ['meeting', 'booking', 'due', 'run'] as const;
export type EventType = (typeof TYPES)[number];
// A booking's event carries its booking's id (backend/modules/channels/calendar/availability.py).
const BOOKED = /^tav/;
export const typeOf = (o: Pick<CalendarOccurrence, 'kind' | 'event_id'>): EventType | null =>
  o.kind === 'run' ? 'run' : o.kind === 'due' ? 'due' : o.kind === 'away' ? null : BOOKED.test(o.event_id ?? '') ? 'booking' : 'meeting';

/** Whose calendars show, as the address says it: nothing for your own, else a comma list of calendar refs and booking
    links (`link:<id>`), or `all`, `bots`, `none`. */
const WHO = /^(all|bots|none|(human|bot|shared|google|link):[^\s,]{1,200})$/;
const WHO_MOST = 300;
export const whoTokens = (raw: string | undefined): string[] => [...new Set((raw ?? '').split(',').filter((t) => WHO.test(t)))].slice(0, WHO_MOST);

/** The same calendars with one more, so an event just added to it is on screen. `mine` is the person's own ref. */
export function whoWith(raw: string | undefined, ref: string, mine: string | undefined): string | undefined {
  const tokens = whoTokens(raw);
  const own = ref === mine;
  if (raw === undefined) return own || !mine ? undefined : `${mine},${ref}`;
  if (tokens.includes(ref) || (tokens.includes('all') && /^(human|bot):/.test(ref)) || (tokens.includes('bots') && ref.startsWith('bot:'))) return raw;
  const rest = tokens.filter((t) => t !== 'none');
  return own && !rest.length ? undefined : [...rest, ref].join(',');
}

/** The calendar's address, checked: a view and a date, whose calendars, the open panel, words to find; in List, which
    meetings. */
export interface CalendarSearch {
  view?: CalView;
  date?: string;
  panel?: string;
  q?: string;
  review?: (typeof REVIEWS)[number];
  /** Comma separated: "summary,tasks". */
  has?: string;
  /** Whose calendars ({@link whoTokens}). */
  who?: string;
  /** Event types that do not show: "due,run". */
  off?: string;
}

/** The calendar's address with some of it changed: what every link on the page points at. */
export type At = (patch: CalendarSearch, drop?: 'panel') => CalendarSearch;

const listOf = <T extends string>(all: readonly T[], raw: unknown): T[] => (typeof raw === 'string' ? all.filter((x) => raw.split(',').includes(x)) : []);

/** A comma list in the address with one value turned on or off, or undefined when it is empty. */
export function toggled<T extends string>(all: readonly T[], raw: string | undefined, v: T): string | undefined {
  const now = listOf(all, raw);
  const next = now.includes(v) ? now.filter((x) => x !== v) : [...now, v];
  return next.length ? all.filter((x) => next.includes(x)).join(',') : undefined;
}
export const hasOf = (raw: string | undefined): Has[] => listOf(HAS, raw);
export const offOf = (raw: string | undefined): EventType[] => listOf(TYPES, raw);

export function calendarFeeds(search: CalendarSearch) {
  const list = search.view === 'list';
  const showUpcoming = list && !search.review && !hasOf(search.has).length;
  const found = showUpcoming && !!search.q;
  return {
    list,
    range: !list || (!found && (showUpcoming || panelOf(search.panel)?.kind === 'event')),
    found,
    live: showUpcoming,
  };
}

export function calendarSearch(raw: Record<string, unknown>): CalendarSearch {
  const out: CalendarSearch = {};
  if (typeof raw.view === 'string' && (VIEWS as readonly string[]).includes(raw.view)) out.view = raw.view as CalView;
  if (typeof raw.date === 'string' && parseDay(raw.date)) out.date = raw.date;
  if (typeof raw.panel === 'string' && panelOf(raw.panel)) out.panel = raw.panel;
  if (typeof raw.q === 'string' && raw.q.trim()) out.q = raw.q.slice(0, 200);
  if (typeof raw.review === 'string' && (REVIEWS as readonly string[]).includes(raw.review)) out.review = raw.review as CalendarSearch['review'];
  const has = listOf(HAS, raw.has);
  if (has.length) out.has = has.join(',');
  const who = typeof raw.who === 'string' ? whoTokens(raw.who) : [];
  if (who.length) out.who = who.join(',');
  const off = listOf(TYPES, raw.off);
  if (off.length) out.off = off.join(',');
  return out;
}

/** Where a logged transcript came from (meetings.ts IMPORT_SOURCES); the server files it under that source. */
export const TRANSCRIPT_SOURCES = [
  ['upload', 'Upload'],
  ['zoom', 'Zoom'],
  ['google-meet', 'Google Meet'],
  ['granola', 'Granola'],
  ['otter', 'Otter'],
  ['fireflies', 'Fireflies'],
  ['other', 'Other'],
] as const;
export type TranscriptSource = (typeof TRANSCRIPT_SOURCES)[number][0];
export const TRANSCRIPT_SOURCE_IDS = TRANSCRIPT_SOURCES.map(([v]) => v);

/* ---------------------------------------------------------------- working hours */

/** The week a person works, as their calendar settings say it: "mon,tue", "09:00", "17:30", in their own zone. */
export interface WorkWeek {
  days: readonly string[];
  starts: string;
  ends: string;
  zone: string;
}
export const WEEKDAYS = ['sun', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat'] as const;

const zoned = new Map<string, Intl.DateTimeFormat>();
/** How far a zone is ahead of UTC at an instant, in ms; 0 for a zone the browser does not know. */
function aheadOf(zone: string, at: number): number {
  try {
    let f = zoned.get(zone);
    if (!f) {
      f = new Intl.DateTimeFormat('en-US', { timeZone: zone, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric' });
      zoned.set(zone, f);
    }
    const n = Object.fromEntries(f.formatToParts(at).map((x) => [x.type, Number(x.value)]));
    return Date.UTC(n.year ?? 0, (n.month ?? 1) - 1, n.day, n.hour, n.minute, n.second) - Math.floor(at / 1000) * 1000;
  } catch {
    return 0;
  }
}

/** The minutes of `day`, on this device's clock, that a week's hours cover: [from, to) pairs in order. */
export function onShift(w: WorkWeek, day: Date): [number, number][] {
  const lo = day.getTime();
  const hi = addDays(day, 1).getTime();
  const mins = (hm: string) => Number(hm.slice(0, 2)) * 60 + Number(hm.slice(3, 5));
  const out: [number, number][] = [];
  // a day in another zone can begin on the one before or after it here
  for (const n of [-1, 0, 1]) {
    const there = Date.UTC(day.getFullYear(), day.getMonth(), day.getDate() + n);
    if (!w.days.includes(WEEKDAYS[new Date(there).getUTCDay()] as string)) continue;
    const at = (m: number) => {
      const wall = there + m * 60_000;
      return wall - aheadOf(w.zone, wall - aheadOf(w.zone, wall));
    };
    const a = Math.max(lo, at(mins(w.starts)));
    const b = Math.min(hi, at(mins(w.ends)));
    if (a < b) out.push([minutes(new Date(a)), b === hi ? 1440 : minutes(new Date(b))]);
  }
  return out.sort((x, y) => x[0] - y[0]);
}

/** What no one covers: the rest of the day around these hours. */
export function offShift(on: readonly (readonly [number, number])[]): [number, number][] {
  const out: [number, number][] = [];
  let t = 0;
  for (const [a, b] of [...on].sort((x, y) => x[0] - y[0])) {
    if (a > t) out.push([t, a]);
    t = Math.max(t, b);
  }
  if (t < 1440) out.push([t, 1440]);
  return out;
}

/** "Mon-Fri", "Mon-Sat", "Mon, Wed, Fri", "every day". */
export function daysWords(days: readonly string[]): string {
  const on = [1, 2, 3, 4, 5, 6, 0].filter((i) => days.includes(WEEKDAYS[i] as string));
  if (on.length === 7) return 'every day';
  const name = (i: number) => DOW[i] as string;
  const run = on.length > 2 && on.every((d, i) => i === 0 || (d || 7) === ((on[i - 1] as number) || 7) + 1);
  return run ? `${name(on[0] as number)}-${name(on.at(-1) as number)}` : on.map(name).join(', ');
}

/** "PT", "ET", "GMT+2": a zone in as few letters as it has; its city when it has none. */
export function zoneWords(zone: string): string {
  try {
    const name = new Intl.DateTimeFormat('en-US', { timeZone: zone, timeZoneName: 'shortGeneric' }).formatToParts(0).find((x) => x.type === 'timeZoneName')?.value ?? '';
    if (/^[A-Z]{2,4}$/.test(name) || /^GMT/.test(name)) return name;
  } catch {
    return zone;
  }
  return (zone.split('/').at(-1) ?? zone).replace(/_/g, ' ');
}
