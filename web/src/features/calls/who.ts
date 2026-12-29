// Whose calendars are on screen: the roster to pick from, what the address says, and one event out of its copies.
import { useQueries, useQuery } from '@tanstack/react-query';
import type { CalendarOccurrence } from '@/api/schema';
import { useIdentities, type ActorIdentity } from '@/data';
import { whoTokens, type Range, type WorkWeek } from './model';
import { useMe } from './parts';
import { bookedQuery, calendarsQuery, eventsQuery, linksQuery, WHO_AT_ONCE, type BookingLink } from './queries';

/** One calendar to show or hide. A booking link is one too: what was booked through it, on its hosts' calendars. */
export interface Cal {
  /** `human:<id>`, `bot:<id>`, `shared:<id>`, `google:<id>` or `link:<id>`. */
  id: string;
  kind: 'person' | 'bot' | 'other' | 'link';
  name: string;
  /** A quiet word after the name: You, a team, a link's hosts. */
  note: string;
  /** A link's hosts, and its endpoint's slug. */
  hosts?: string[];
  slug?: string;
}

export interface Roster {
  me: string | undefined;
  cals: Cal[];
  byId: ReadonlyMap<string, Cal>;
  teams: Team[];
  /** An agent has several id forms; every one of them as the directory's. */
  canon: (ref: string) => string;
}

export interface Team {
  name: string;
  ids: string[];
}

export function teamsOf(actors: readonly ActorIdentity[]): Team[] {
  const m = new Map<string, string[]>();
  for (const a of actors) if (a.team) m.set(a.team, [...(m.get(a.team) ?? []), a.id]);
  return [...m].map(([name, ids]) => ({ name, ids })).sort((a, b) => a.name.localeCompare(b.name));
}

/** Only who manages an endpoint can read what was booked on it, and only they are given its slug. */
const linkCal = (l: BookingLink): Cal[] =>
  l.slug ? [{ id: `link:${l.id}`, kind: 'link', name: l.title, note: l.hosts.map((h) => h.name).join(' + '), hosts: l.hosts.map((h) => h.id), slug: l.slug }] : [];

/** Everyone's calendar to pick from: you, the people, the agents, shared and other Google calendars, then the links. */
export function useRoster(): Roster {
  const me = useMe();
  const dir = useIdentities();
  const links = useQuery(linksQuery).data?.links ?? [];
  const listed = useQuery(calendarsQuery).data?.calendars ?? [];
  const actors = dir?.actors ?? [];
  const mine = actors.find((a) => a.id === me);
  const people = actors.filter((a) => a.kind === 'person' && a.id !== me);
  const bots = actors.filter((a) => a.kind === 'agent');
  const cals: Cal[] = [
    ...(me ? [{ id: me, kind: 'person' as const, name: mine?.name ?? 'You', note: mine ? 'You' : '' }] : []),
    ...people.map((a) => ({ id: a.id, kind: 'person' as const, name: a.name, note: a.team ?? '' })),
    ...bots.map((a) => ({ id: a.id, kind: 'bot' as const, name: a.name, note: a.team ?? '' })),
    ...listed.filter((c) => c.type === 'shared' || c.type === 'google').map((c) => ({ id: c.ref, kind: 'other' as const, name: c.name, note: '' })),
    ...links.flatMap(linkCal),
  ];
  return { me, cals, byId: new Map(cals.map((c) => [c.id, c])), teams: teamsOf(actors), canon: (ref) => dir?.byId[ref]?.id ?? ref };
}

const idsOf = (r: Roster, ...kinds: Cal['kind'][]) => r.cals.filter((c) => kinds.includes(c.kind)).map((c) => c.id);

/** The calendars the address asks for, in the roster's order. `null`: only yours, the server's own default. */
export function shownOf(raw: string | undefined, r: Roster): string[] | null {
  if (raw === undefined) return null;
  const tokens = whoTokens(raw);
  const ids = new Set(
    tokens.flatMap((t) => (t === 'all' ? idsOf(r, 'person', 'bot') : t === 'bots' ? idsOf(r, 'bot') : t === 'none' ? [] : [r.canon(t)])),
  );
  if (r.me && ids.size === 1 && ids.has(r.me)) return null;
  const known = r.cals.filter((c) => ids.delete(c.id)).map((c) => c.id);
  return [...known, ...ids];
}

const same = (a: readonly string[], b: readonly string[]) => a.length === b.length && a.every((x) => b.includes(x));

/** The address for these calendars. Everyone and Bots stay words, so a teammate who joins later is in them. */
export function whoOf(ids: readonly string[], r: Roster): string | undefined {
  const all = idsOf(r, 'person', 'bot');
  const bots = idsOf(r, 'bot');
  if (!ids.length) return 'none';
  if (r.me && same(ids, [r.me])) return undefined;
  if (same(ids, all)) return 'all';
  if (same(ids, bots)) return 'bots';
  return r.cals.filter((c) => ids.includes(c.id)).map((c) => c.id).concat(ids.filter((i) => !r.byId.has(i))).join(',');
}

const COLORS = 8;
/** A colour for each calendar: its own by its place in the roster, unless another on screen has it and one is free. */
export function colorsOf(shown: readonly string[], r: Roster): (id: string) => string {
  const home = new Map(r.cals.map((c, i) => [c.id, i % COLORS]));
  const got = new Map<string, number>();
  const used = new Set<number>();
  for (const id of shown) {
    let slot = home.get(id) ?? 0;
    while (used.size < COLORS && used.has(slot)) slot = (slot + 1) % COLORS;
    used.add(slot);
    got.set(id, slot);
  }
  return (id) => `var(--cal-${(got.get(id) ?? home.get(id) ?? 0) + 1})`;
}

/** An event with every calendar on screen that has it, and the ids its other copies go by. */
export interface Shown extends CalendarOccurrence {
  on: string[];
  ids: string[];
}

/** The same event is one occurrence on each calendar that has it. Google names its copies apart, but not their event. */
const sameAs = (o: CalendarOccurrence) => (o.kind === 'event' && o.event_id && !o.busy_only ? `${o.event_id}|${o.start}` : o.occurrence_id);
/** The copy to open: the one this person can change or join, else their own. */
const worth = (o: CalendarOccurrence, me: string | undefined) => (o.can.edit ? 4 : 0) + (o.can.join ? 2 : 0) + (o.calendar.ref === me ? 1 : 0);

/** The events on these calendars, each once. `booked` says which events came through which link; a link's hosts who are
    not on screen themselves are read for those alone. */
export function merge(
  lists: readonly (readonly CalendarOccurrence[])[],
  shown: readonly string[],
  r: Pick<Roster, 'me' | 'canon'>,
  booked: ReadonlyMap<string, string> = new Map(),
): Shown[] {
  const on = new Set(shown);
  const out = new Map<string, Shown>();
  for (const o of lists.flat()) {
    // one just added has no calendar yet: it is on its maker's
    const cal = o.calendar.ref ? r.canon(o.calendar.ref) : (r.me ?? '');
    const link = o.event_id ? booked.get(o.event_id) : undefined;
    const refs = [...(on.has(cal) ? [cal] : []), ...(link ? [link] : [])];
    if (!refs.length) continue;
    const key = sameAs(o);
    const was = out.get(key);
    if (!was) {
      out.set(key, { ...o, on: refs, ids: [o.occurrence_id] });
      continue;
    }
    const best = worth(o, r.me) > worth(was, r.me) ? o : was;
    out.set(key, { ...best, on: [...new Set([...was.on, ...refs])], ids: [...new Set([...was.ids, o.occurrence_id])] });
  }
  const order = (x: string) => shown.indexOf(x);
  return [...out.values()].map((o) => (o.on.length > 1 ? { ...o, on: [...o.on].sort((a, b) => order(a) - order(b)) } : o));
}

/** One read a calendar while there are a few, so showing one more reads that one alone. Past that, whole blocks of the
    roster, so one more or less reads its own block again and no other. */
export function chunksOf(refs: readonly string[], r: Pick<Roster, 'cals'>): string[] {
  if (refs.length <= 8) return [...refs];
  const at = new Map(r.cals.map((c, i) => [c.id, i]));
  const blocks = new Map<number, string[]>();
  for (const ref of refs) {
    const k = Math.floor((at.get(ref) ?? r.cals.length) / WHO_AT_ONCE);
    blocks.set(k, [...(blocks.get(k) ?? []), ref]);
  }
  const out: string[] = [];
  for (const b of blocks.values()) for (let i = 0; i < b.length; i += WHO_AT_ONCE) out.push(b.slice(i, i + WHO_AT_ONCE).join(','));
  return out;
}

export interface Feed {
  events: Shown[];
  /** Nothing has come yet. */
  pending: boolean;
  error: boolean;
  /** Whose calendar could not be read: theirs is not an empty one. */
  unread: string[];
  /** An agent's runs a day, where a long range sends a count in place of each. */
  counts: ReadonlyMap<string, number>;
  reads: { isError: boolean; isFetching: boolean; refetch: () => unknown; error: unknown }[];
}

/** Everything in a range on the calendars shown. `shown` null is the person's own, read without saying who. */
export function useFeed(range: Range, shown: readonly string[] | null, r: Roster, on: boolean): Feed {
  const links = (shown ?? []).flatMap((id) => r.byId.get(id) ?? []).filter((c) => c.kind === 'link');
  const refs = shown ? [...new Set([...shown.filter((id) => !id.startsWith('link:')), ...links.flatMap((l) => (l.hosts ?? []).map(r.canon))])] : [];
  const reads = useQueries({
    queries: (shown ? chunksOf(refs, r) : [undefined]).map((who) => ({ ...eventsQuery(range.from, range.to, who === r.me ? undefined : who), enabled: on })),
  });
  const booked = useQueries({ queries: links.map((l) => ({ ...bookedQuery(l.slug ?? '', range.from, range.to), enabled: on && !!l.slug })) });
  // a link in the address that the roster lacks: its own read is late or failed, and it is not an empty calendar
  const named = useQuery(linksQuery);
  const lost = !!shown?.some((id) => id.startsWith('link:') && !r.byId.has(id)) && !named.isSuccess ? [named] : [];
  const through = new Map(booked.flatMap((b, i) => (b.data?.events ?? []).map((e) => [e, links[i]?.id ?? ''] as const)));
  const mine = r.me ?? '';
  const lists = reads.map((q) => q.data?.occurrences ?? []);
  const counts = new Map<string, number>();
  for (const q of reads) for (const c of q.data?.month_counts ?? []) counts.set(c.date, (counts.get(c.date) ?? 0) + c.count);
  return {
    events: shown ? merge(lists, shown, r, through) : lists.flat().map((o) => ({ ...o, on: [mine], ids: [o.occurrence_id] })),
    pending: on && reads.length + lost.length > 0 && [...reads, ...lost].every((q) => q.isPending),
    error: [...reads, ...booked, ...lost].some((q) => q.isError),
    unread: [...new Set(reads.flatMap((q) => q.data?.errors ?? []).map((e) => r.byId.get(r.canon(e.ref))?.name ?? e.ref))],
    counts,
    reads: [...reads, ...booked, ...lost],
  };
}

/** What the views draw with: which calendars, in what colours, and whose hours. */
export interface Look {
  ids: readonly string[];
  /** Several calendars are laid over each other, so an event says whose it is. */
  multi: boolean;
  color: (id: string) => string;
  nameOf: (id: string) => string;
  /** A calendar's working week, while time off shift is shaded; null when it has none (an agent, a shared calendar). */
  week?: (id: string) => WorkWeek[] | null;
  /** Dims what does not match while something is being looked for. */
  hit?: (o: Shown) => boolean;
}

/** One colour, or each calendar's in its own stretch of the bar. */
export function accent(on: readonly string[], color: Look['color']): string {
  if (on.length < 2) return on[0] ? color(on[0]) : 'var(--faint)';
  const n = on.length;
  return `linear-gradient(${on.map((id, i) => `${color(id)} ${(i * 100) / n}% ${((i + 1) * 100) / n}%`).join(',')})`;
}
