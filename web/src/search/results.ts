import * as z from 'zod/mini';
import type { AnyAction, Ctx } from '@/actions';
import { isGoneView, isOffView, pageKey, recentViewsNow, recentWho, viewKey, type RecentView } from '@/data';
import type { IconName } from '@/kit/Icon';
import { stripTitleTags } from '@/lib/titleTags';
import type { SearchHit, SearchProvider } from './providers';

export interface Group {
  name: string;
  hits: SearchHit[];
  /** The provider's boost (define.ts). */
  boost?: number;
}

// v2: kept for one person in one company (data/recentViews.ts recentWho); the unscoped list before it reads as empty
const RECENT_KEY = 'tico-next:search-recent.v2';
const RECENT_MAX = 6;
export const RECENT = 'Recent';
/** The top bar's Recent views (data/recentViews.ts), first in Search with nothing typed. */
export const VIEWS = 'Recent views';
export const ACTIONS = 'Actions';

const words = (q: string) => q.toLowerCase().split(/\s+/).filter(Boolean);

/** Every word of the query is somewhere in the text. */
export function matches(text: string, q: string): boolean {
  const t = text.toLowerCase();
  return words(q).every((w) => t.includes(w));
}

const esc = (w: string) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
/** Leading marks a name may carry ("#concierge", "#412"), not part of what is typed. */
const bare = (t: string) => t.replace(/^[^\p{L}\p{N}]+/u, '');

/**
 * How well a text answers the words, for ranking: 0 when a word is missing. The whole text, then its start, then the
 * start of a word for every word, then anywhere; and among those a short text the words mostly fill beats a long one,
 * so a teammate, a page or a setting by its name comes before a task that mentions it.
 */
export function score(text: string, q: string): number {
  const t = text.toLowerCase().trim();
  const ws = words(q);
  if (!ws.length || !ws.every((w) => t.includes(w))) return 0;
  const phrase = bare(ws.join(' '));
  const name = bare(t);
  const atWord = (w: string) => new RegExp(`(^|[^\\p{L}\\p{N}])${esc(bare(w) || w)}`, 'u').test(t);
  const base = name === phrase ? 1000 : name.startsWith(phrase) ? 600 : ws.every(atWord) ? 400 : 200;
  return base + Math.round(400 * Math.min(1, phrase.length / Math.max(1, name.length)));
}

/** A hit's score: by its title or its own name, whichever answers better. */
export const hitScore = (h: SearchHit, q: string): number => Math.max(score(h.title, q), h.name ? score(h.name, q) : 0);

/** What a hit does: two hits that do the same are one thing. */
export const runKey = (h: SearchHit) => `${h.run.id}:${JSON.stringify(h.run.input)}`;

/**
 * The groups, best answer first: each by its best hit, ties in provider order (Actions last). Nothing shows twice: a
 * thing two groups find stays in the better one, and an action that only opens a thing already found ("Open
 * Engineering" beside the Engineering pipeline) is left out.
 */
export function rank(groups: Group[], q: string): Group[] {
  const found = groups.filter((g) => g.name !== ACTIONS);
  const runs = new Set(found.flatMap((g) => g.hits.map(runKey)));
  const opens = new Set(found.flatMap((g) => g.hits.map((h) => `open ${h.title.toLowerCase()}`)));
  const out = groups
    .map((g) => (g.name === ACTIONS ? { ...g, hits: g.hits.filter((h) => !runs.has(runKey(h)) && !opens.has(h.title.toLowerCase())) } : g))
    .filter((g) => g.hits.length);
  const best = new Map(out.map((g) => [g, Math.max(...g.hits.map((h) => hitScore(h, q))) + (g.boost ?? 0)]));
  const seen = new Set<string>();
  return out
    .map((g, i) => ({ g, i }))
    .sort((a, b) => best.get(b.g)! - best.get(a.g)! || a.i - b.i)
    .map(({ g }) => ({ ...g, hits: g.hits.filter((h) => !seen.has(runKey(h)) && !!seen.add(runKey(h))) }))
    .filter((g) => g.hits.length);
}

/**
 * The groups as they are drawn side by side: People first, then best answer first. With `drawn` (the person is on them,
 * by pointer or arrows) every row drawn keeps its place, and what came since goes after: a group's late rows come as a
 * second group of its name, at the end.
 */
export function steady(drawn: Group[], next: Group[]): Group[] {
  const order = [...next.filter((g) => g.name === PEOPLE), ...next.filter((g) => g.name !== PEOPLE)];
  const had = new Set(drawn.flatMap((g) => g.hits.flatMap((h) => [runKey(h), `${g.name}:${h.key}`])));
  const late = order.map((g) => ({ ...g, hits: g.hits.filter((h) => !had.has(runKey(h)) && !had.has(`${g.name}:${h.key}`)) }));
  return drawn.length ? [...drawn, ...late.filter((g) => g.hits.length)] : order;
}

/** The text cut into plain and matched runs, for `<mark>`. */
export function highlight(text: string, q: string): { text: string; hit: boolean }[] {
  const ws = words(q).map(esc);
  if (!ws.length) return [{ text, hit: false }];
  return text
    .split(new RegExp(`(${ws.join('|')})`, 'gi'))
    .filter(Boolean)
    .map((part) => ({ text: part, hit: ws.some((w) => new RegExp(`^${w}$`, 'i').test(part)) }));
}

export const TASKS = 'Tasks';
export const PEOPLE = 'People';
/** The kinds that always have a pill once words are typed, in this order after All; any other group with hits
    (Pipelines, Settings, Actions…) gets one after them. */
const KINDS = [PEOPLE, TASKS, 'Threads', 'Files'];
/** A pill's name where it is not its group's: a thread is found by what was said in it. */
const PILL_NAME: Record<string, string> = { Threads: 'Comments' };
export const labelOf = (group: string): string => PILL_NAME[group] ?? group;

export interface Pill {
  /** The group it shows (Group.name). */
  group: string;
  label: string;
  /** Open first, then the finished ones (finishedLast). */
  hits: SearchHit[];
}

/** The results as pills: the fixed kinds, empty or not, then the other groups that found something, best first. All,
    the pill none picked is, is the dialog's own. */
export function pillsOf(found: Group[]): Pill[] {
  const groups = joined(found);
  const by = new Map(groups.map((g) => [g.name, g.hits]));
  const pill = (group: string, hits: SearchHit[]): Pill => ({ group, label: labelOf(group), hits: finishedLast(hits) });
  return [...KINDS.map((k) => pill(k, by.get(k) ?? [])), ...groups.filter((g) => !KINDS.includes(g.name)).map((g) => pill(g.name, g.hits))];
}

/** What kind of thing a row is, said quietly on it in the one best-first list. */
const TAGS: Record<string, string> = {
  Tasks: 'Task',
  Threads: 'Comment',
  Files: 'File',
  Docs: 'Doc',
  Skills: 'Skill',
  Tools: 'Tool',
  Contacts: 'Contact',
  Pipelines: 'Board',
  Pages: 'Page',
  Settings: 'Setting',
  Routines: 'Routine',
  Meetings: 'Meeting',
  Actions: 'Action',
};

/** An agent's row: its face says so, or its key does. */
export const isBot = (h: SearchHit): boolean => h.key.startsWith('bot:') || (!!h.lead && 'face' in h.lead && !!h.lead.face.bot);

export const tagOf = (h: SearchHit, group: string): string => (group === PEOPLE ? (isBot(h) ? 'Agent' : 'Person') : (TAGS[group] ?? group));

/** A match at the start of the name's words or better: what a teammate's lift needs. */
const STRONG = 400;
/** A teammate found by name comes before a thing named after them (as People's provider boost ranks its group). */
const PEOPLE_LIFT = 150;
/** An agent a little ahead of a person who answers as well: typing a role finds the agent that holds it. */
const BOT_EDGE = 25;
/** A finished task a little after an open thing that answers as well. */
const ENDED_DROP = 150;

/** A hit's score where agents and people share a list: an agent a little ahead on a strong match. */
export const mateScore = (h: SearchHit, q: string): number => {
  const s = hitScore(h, q);
  return s >= STRONG && isBot(h) ? s + BOT_EDGE : s;
};

/** A hit's place in the one best-first list: a teammate lifted on a strong match, a finished task let down. */
export function bestScore(h: SearchHit, group: string, q: string): number {
  const s = mateScore(h, q);
  return s + (group === PEOPLE && s >= STRONG ? PEOPLE_LIFT : 0) - (h.ended ? ENDED_DROP : 0);
}

export interface Best {
  hit: SearchHit;
  /** Its kind, for the row (tagOf). */
  tag: string;
}

/** Every hit in one list, best answer first. Each group keeps its own order (a server's is its ranking; finished tasks
    after open ones) and the lists merge by score, ties to the earlier group. */
export function bestFirst(groups: Group[], q: string): Best[] {
  const queues = groups.map((g) => finishedLast(g.hits).map((hit) => ({ hit, tag: tagOf(hit, g.name), s: bestScore(hit, g.name, q) })));
  const out: Best[] = [];
  for (;;) {
    let pick: (typeof queues)[number] | undefined;
    for (const list of queues) if (list.length && (!pick || list[0]!.s > pick[0]!.s)) pick = list;
    if (!pick) return out;
    const { hit, tag } = pick.shift()!;
    out.push({ hit, tag });
  }
}

/** Open things first, in their order; then the done and closed tasks, in theirs, under a divider. */
export const finishedLast = (hits: SearchHit[]): SearchHit[] => [...hits.filter((h) => !h.ended), ...hits.filter((h) => h.ended)];

const norm = (t: string) => t.toLowerCase().replace(/\s+/g, ' ').trim();
const numberOf = (q: string) => norm(q).replace(/^#/, '');

/** A task's row: only a task's title carries leading filing tags ("(B)") to drop. */
const isTask = (h: SearchHit): boolean => /^task:\d+$/.test(h.key);
const bareTitle = (h: SearchHit): string => (isTask(h) ? stripTitleTags(h.title) : h.title);

/** The words are a task's number ("412", "#412", or the id its board shows, which its provider names it by). */
const numberHit = (h: SearchHit, q: string): boolean =>
  h.number !== undefined && !!norm(q) && (numberOf(q) === String(h.number) || (!!h.name && norm(h.name) === norm(q)));

/** The words name the hit exactly: its whole title (with or without a task's leading tags), its own name, or a task's
    number. Only such a hit opens on Enter without being picked; any other words add a task. */
export function isExact(h: SearchHit, q: string): boolean {
  const w = norm(q);
  if (!w) return false;
  return numberHit(h, q) || [h.title, bareTitle(h), h.name].some((t) => t !== undefined && norm(t) === w);
}

/** A row's title as Search draws it: a task's leading tags ("(B)") only when a searched word is found in them and not
    in the rest, and its number only when the number is what was searched for. */
export function shownTitle(h: SearchHit, q: string): { title: string; number?: string } {
  const bare = bareTitle(h);
  const tags = bare === h.title ? '' : h.title.slice(0, h.title.lastIndexOf(bare)).toLowerCase();
  const inTags = words(q).some((w) => {
    const t = w.replace(/^\(|\)$/g, '');
    return !!t && tags.includes(t) && !bare.toLowerCase().includes(t);
  });
  return { title: inTags ? h.title : bare, ...(numberHit(h, q) && { number: `#${h.number}` }) };
}

/** The titles two or more of these rows show: each of those rows says where it lives (its aside) after its title. */
export function sharedTitles(hits: SearchHit[], q: string): Set<string> {
  const seen = new Set<string>();
  const twice = new Set<string>();
  for (const h of hits) {
    const t = norm(shownTitle(h, q).title);
    if (seen.has(t)) twice.add(t);
    seen.add(t);
  }
  return twice;
}

/** Whether this row says where it lives: another row shows the same title. */
export const showsAside = (h: SearchHit, q: string, shared: Set<string>): boolean => !!h.aside && shared.has(norm(shownTitle(h, q).title));

/** Rows the actions themselves offer: each `offer()` row, or the action alone when it needs no input. */
export function actionHits(q: string, actions: Iterable<AnyAction>, ctx: Ctx | null): SearchHit[] {
  if (!ctx) return [];
  const out: SearchHit[] = [];
  for (const a of actions) {
    if (a.id === 'search.open') continue;
    const rows = a.offer ? a.offer(ctx) : z.safeParse(a.input, {}).success ? [{ input: {} as unknown }] : [];
    for (const row of rows) {
      const title = row.title ?? a.title;
      if (!matches(title, q)) continue;
      try {
        if (a.can && !a.can(ctx, row.input)) continue;
      } catch {
        continue;
      }
      out.push({ key: `${a.id}:${JSON.stringify(row.input)}`, title, lead: { icon: 'spark' }, run: { id: a.id, input: row.input } });
    }
  }
  return out;
}

/** How long the typing must pause before the server is asked. */
export const REMOTE_WAIT_MS = 150;

/** Resolves after `ms`, or false at once when the person types on. */
const pause = (ms: number, signal: AbortSignal) =>
  new Promise<boolean>((done) => {
    if (signal.aborted) return done(false);
    const stop = () => {
      clearTimeout(t);
      done(false);
    };
    const t = setTimeout(() => {
      signal.removeEventListener('abort', stop);
      done(true);
    }, ms);
    signal.addEventListener('abort', stop, { once: true });
  });

/** Providers that share a group's name show as one group, in provider order: Threads by name from the list at once,
    then by what was said in them when the server answers. */
function joined(groups: Group[]): Group[] {
  const byName = new Map<string, Group>();
  for (const g of groups) {
    const had = byName.get(g.name);
    if (!had) byName.set(g.name, g);
    else {
      const boost = Math.max(had.boost ?? 0, g.boost ?? 0);
      byName.set(g.name, { name: g.name, hits: [...had.hits, ...g.hits], ...(boost ? { boost } : {}) });
    }
  }
  return [...byName.values()];
}

/**
 * The groups for a query, in provider order, with actions last. Publish each group as it arrives: a provider
 * searching a list can have a cold cache, and its read should hold up neither the local results nor the search
 * debounce. A provider that fails drops out quietly.
 */
export async function gather(
  q: string,
  from: SearchProvider[],
  actions: Iterable<AnyAction>,
  ctx: Ctx | null,
  signal: AbortSignal,
  early?: (groups: Group[]) => void,
): Promise<Group[]> {
  if (!q.trim()) return empty(recentViewsNow(), readRecent());
  const wait = from.some((p) => p.remote) ? pause(REMOTE_WAIT_MS, signal) : undefined;
  const found = new Map<SearchProvider, Group>();
  const acts = { name: ACTIONS, hits: actionHits(q, actions, ctx) };
  const groups = () => rank([...joined(from.flatMap((p) => found.get(p) ?? [])), ...(acts.hits.length ? [acts] : [])], q);
  if (acts.hits.length && !signal.aborted) early?.(groups());
  await Promise.all(
    from.map(async (p) => {
      if (p.remote && !(await wait)) return;
      if (signal.aborted) return;
      let hits: SearchHit[];
      try {
        hits = await p.find(q, signal);
      } catch {
        return;
      }
      if (!hits.length || signal.aborted) return;
      // a list searched here, best first (an agent a little ahead of a person); a server's own order is its ranking
      if (!p.remote) hits = hits.map((h, i) => ({ h, i, s: mateScore(h, q) })).sort((a, b) => b.s - a.s || a.i - b.i).map(({ h }) => h);
      found.set(p, { name: p.group, hits, ...(p.boost ? { boost: p.boost } : {}) });
      early?.(groups());
    }),
  );
  return groups();
}

/** A Recent view's icon, by the first part of its address: the menu's own mark where there is one, else a clock. Read
    by pattern, not `new URL`: a stored address can be one URL would throw on ('//['). */
const VIEW_ICONS: Record<string, IconName> = {
  task: 'tasks',
  tasks: 'tasks',
  'needs-you': 'tasks',
  updates: 'updates',
  threads: 'threads',
  library: 'file',
  settings: 'gear',
  calendar: 'calendar',
  company: 'company',
};
export function viewIcon(v: RecentView): IconName {
  if (v.key.startsWith('task:')) return 'tasks';
  const top = /^\/([^/?#]+)/.exec(v.to)?.[1] ?? '';
  return VIEW_ICONS[top] ?? 'clock';
}

/** A Recent views row as a Search row: it opens the view as it was last seen. */
export const viewHit = (v: RecentView): SearchHit => ({
  key: `view:${v.key}`,
  title: v.trail.join(' › '),
  lead: { icon: viewIcon(v) },
  run: { id: 'shell.openView', input: { to: v.to } },
});
export const isViewHit = (h: SearchHit) => h.key.startsWith('view:');

/** Which view a Search row opens, where the row says: a task by its number (`task:<n>`, as Recent views keys it), a
    page by its address. Else none, and it is never taken for a Recent views row. */
function viewOf(h: SearchHit): string | undefined {
  if (/^task:\d+$/.test(h.key)) return h.key;
  const input = (h.run.input ?? {}) as { to?: unknown; pipeline?: unknown; thread?: unknown; doc?: unknown };
  const page = (to: string) => {
    const url = new URL(to, 'http://x');
    return viewKey(url.pathname, Object.fromEntries(url.searchParams));
  };
  if (h.run.id === 'shell.goTo' && typeof input.to === 'string') return page(input.to);
  if (h.run.id === 'tasks.open' && typeof input.pipeline === 'string') return pageKey(`/tasks/${encodeURIComponent(input.pipeline)}`);
  if (h.run.id === 'threads.open' && typeof input.thread === 'string') return pageKey(`/threads/${encodeURIComponent(input.thread)}`);
  if (h.run.id === 'docs.open' && typeof input.doc === 'string') return pageKey(`/library/${encodeURIComponent(input.doc)}`);
  return undefined;
}

/** What Search shows with nothing typed: Recent views, then Search's own Recent items that open none of those views
    (the same task, the same page). Two things that only share a name are both shown. */
export function empty(views: RecentView[], recent: SearchHit[]): Group[] {
  const shown = new Set(views.map((v) => v.key));
  const own = recent.filter((h) => {
    const v = viewOf(h);
    return !v || !shown.has(v);
  });
  return [...(views.length ? [{ name: VIEWS, hits: views.map(viewHit) }] : []), ...(own.length ? [{ name: RECENT, hits: own }] : [])];
}

/** A Recent row the app has learned is gone or no longer this person's to see: by its own key (`task:<n>`) or by the
    view it opens (a doc's `page:/library/<id>`, a thread's, a pipeline's). */
const gone = (h: SearchHit): boolean => {
  if (isGoneView(h.key)) return true;
  const v = viewOf(h);
  return !!v && isGoneView(v);
};

/** A Recent row of a module this company runs off: kept on the device, listed again once the module is on. */
const off = (h: SearchHit): boolean => {
  const v = viewOf(h);
  return !!v && isOffView(v);
};

function storedRecent(): SearchHit[] {
  const who = recentWho();
  if (!who) return [];
  try {
    const v = JSON.parse(localStorage.getItem(RECENT_KEY) ?? 'null') as { who?: unknown; hits?: unknown } | null;
    if (!v || v.who !== who || !Array.isArray(v.hits)) return [];
    return (v.hits as SearchHit[]).filter((h) => typeof h?.key === 'string' && typeof h.run?.id === 'string' && !gone(h));
  } catch {
    return [];
  }
}

/** Search's own Recent: only once it is known who is signed in, and only theirs (another account on this device never
    sees it), without a thing the app has learned is gone or no longer theirs to see. */
export function readRecent(): SearchHit[] {
  return storedRecent().filter((h) => !off(h));
}

export function remember(hit: SearchHit): void {
  if (!recentWho()) return;
  try {
    const hits = [hit, ...storedRecent().filter((h) => h.key !== hit.key)].slice(0, RECENT_MAX);
    localStorage.setItem(RECENT_KEY, JSON.stringify({ who: recentWho(), hits }));
  } catch {
    // private window or blocked storage: Recent just stays empty
  }
}
