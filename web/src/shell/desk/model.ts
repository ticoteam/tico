// The desktop's desk: what the address puts where. Pure: the desk (Desk.tsx) and the Team page (Team.tsx) draw from these.
import type { IconName } from '@/kit/Icon';
import type { MenuMate, MenuNode } from '@/shell/Menu';
import { decodePart } from '@/lib/decode';

/** `tico-next:desk.team.sort.v1`: Team (the rail's, a phone's ≡) as the org chart, or the teammates you were last with
    first. */
export const TEAM_SORT_PREF = 'desk.team.sort.v1';
export type TeamSort = 'org' | 'recent';
/** `tico-next:desk.team.seen.v1`: when each teammate's view was last opened here, by its address. */
export const TEAM_SEEN_PREF = 'desk.team.seen.v1';

const parts = (path: string) => path.replace(/^\/next(?=\/|$)/, '').split('/').filter(Boolean);

/** The first part of an address: the page the stage shows; '' at the root (the Assistant). */
export const railPage = (path: string): string => parts(path)[0] ?? '';

/** The Inbox open in the stage: the rail's Inbox lit. */
export const isInbox = (path: string): boolean => railPage(path) === 'inbox';

/** A page of a section: its tab in the section's strip. `id` is its address without the leading slash, as `can`
    takes it ('company/finance'). */
export interface SectionPage {
  id: string;
  label: string;
  to: string;
  /** Other addresses this tab stands for: an old page that now lives inside it (/limits is Access & Budgets). */
  also?: readonly string[];
  /** It also holds whatever else stands under the section by its own id (a doc is one of Files). */
  rest?: true;
}
/** A section of the rail (and a phone's ≡): its row opens `to`, and its strip of pages heads each of them. A section
    with one page or none (Calendar) draws no strip. */
export interface Section {
  id: 'alignment' | 'automations' | 'calendar' | 'library' | 'company';
  label: string;
  icon: IconName;
  to: string;
  pages: readonly SectionPage[];
}

/* The rail's sections under Tasks, in order: what each holds and where it opens. The rail (Rail.tsx), the strip over
   each page (SectionStrip.tsx) and a phone's ≡ (Menu.tsx) all draw from this table. */
export const SECTIONS: readonly Section[] = [
  {
    id: 'alignment',
    label: 'Alignment',
    icon: 'target',
    to: '/alignment',
    pages: [
      { id: 'alignment', label: 'Goals & Plans', to: '/alignment' },
      { id: 'rules', label: 'Rules', to: '/rules' },
      { id: 'permissions', label: 'Access & Budgets', to: '/permissions', also: ['/limits'] },
      { id: 'improve', label: 'Changes', to: '/improve' },
    ],
  },
  {
    id: 'automations',
    label: 'Automations',
    icon: 'orbit',
    to: '/company/routines',
    pages: [
      { id: 'company/routines', label: 'Routines', to: '/company/routines' },
      { id: 'company/listening', label: 'Listening', to: '/company/listening' },
    ],
  },
  { id: 'calendar', label: 'Calendar', icon: 'calendar', to: '/calendar', pages: [] },
  {
    id: 'library',
    label: 'Library',
    icon: 'library',
    to: '/library',
    pages: [
      { id: 'library/tools', label: 'Apps', to: '/library/tools' },
      { id: 'library/files', label: 'Files', to: '/library/files', rest: true },
      { id: 'library/skills', label: 'Skills', to: '/library/skills' },
    ],
  },
  {
    id: 'company',
    label: 'Company',
    icon: 'company',
    to: '/company',
    pages: [
      { id: 'company', label: 'Overview', to: '/company' },
      { id: 'company/finance', label: 'Finance', to: '/company/finance' },
      { id: 'company/products', label: 'Products', to: '/company/products' },
      { id: 'company/risk', label: 'Risk', to: '/company/risk' },
      { id: 'library/contacts', label: 'Contacts', to: '/library/contacts' },
      { id: 'company/usage', label: 'Usage', to: '/company/usage' },
    ],
  },
];

const bare = (path: string) => path.replace(/^\/next(?=\/|$)/, '').replace(/(.)\/$/, '$1') || '/';
const under = (base: string, path: string) => path === base || path.startsWith(`${base}/`);
const addresses = (p: SectionPage) => [p.to, ...(p.also ?? [])];

/** The section an address is in: the one whose page (or own address) is the longest start of it, so
    /company/routines is Automations' and /company/risk/disputes Company's; none outside every section. */
export function sectionOf(path: string): Section | undefined {
  const at = bare(path);
  let best: { section: Section; length: number } | undefined;
  for (const section of SECTIONS)
    for (const to of [section.to, ...section.pages.flatMap(addresses)])
      if (under(to, at) && (!best || to.length > best.length)) best = { section, length: to.length };
  return best?.section;
}

/** The page of its section an address shows: the tab its strip marks. The section's first page is exact (/company is
    Overview alone); the others hold what is under them, and what is under their `also` addresses. */
export function sectionPageOf(path: string): SectionPage | undefined {
  const at = bare(path);
  const section = sectionOf(at);
  const pages = section?.pages ?? [];
  let best: { page: SectionPage; length: number } | undefined;
  for (const p of pages)
    for (const to of addresses(p))
      if ((to === at || (to !== section?.to && under(to, at))) && (!best || to.length > best.length)) best = { page: p, length: to.length };
  return best?.page ?? pages.find((p) => p.rest);
}

/** A teammate a chat address names (`agent:`/`bot:`, `person:`/`human:`), as their view's address (`/team/<who>`);
    none for a thread's own address (support, a team's thread). */
export function teammateOf(chat: string): string | null {
  const m = /^(agent|bot|person|human):(.+)$/.exec(chat);
  return m ? `/team/${encodeURIComponent(m[2]!)}` : null;
}

/** A teammate the thread pings, by their tasks from it: one waits on you, one is open (being worked on), or all done. */
export type Ping = 'ask' | 'work' | 'done';
const RANK: Record<Ping, number> = { done: 0, work: 1, ask: 2 };

/** Each owner's ping from the thread's tasks: the strongest of their tasks (waits on you, then open, then done). A
    closed task (cancelled), a task with no owner and one of your own (`me`) ping no one. */
export function pingsOf(
  tasks: readonly { id: string; owner_id?: string | null; status: string }[],
  needs: ReadonlySet<string> | undefined,
  me?: string,
): Map<string, Ping> {
  const out = new Map<string, Ping>();
  for (const t of tasks) {
    if (!t.owner_id || t.owner_id === me) continue;
    const p: Ping | null = needs?.has(t.id) ? 'ask' : t.status === 'open' ? 'work' : t.status === 'done' ? 'done' : null;
    if (!p) continue;
    const had = out.get(t.owner_id);
    if (!had || RANK[p] > RANK[had]) out.set(t.owner_id, p);
  }
  return out;
}

/** The pings in the order the faces show them: who waits on you, then who works, then who is done, each kept in the
    thread's own order (the sort is stable). */
export function byUrgency(pings: ReadonlyMap<string, Ping>): [string, Ping][] {
  return [...pings].sort((a, b) => RANK[b[1]] - RANK[a[1]]);
}

/** `tico-next:desk.team.shut.v1`: the rows of the rail's org chart the person closed, by key (every row is open until
    then). */
export const TEAM_SHUT_PREF = 'desk.team.shut.v1';

/** The org chart's rows top to bottom, each with its depth: every row, or with `shut` the ones under a closed row left
    out. */
export function flatOrg(org: readonly MenuNode[], shut?: (key: string) => boolean): { node: MenuNode; depth: number }[] {
  const out: { node: MenuNode; depth: number }[] = [];
  const walk = (nodes: readonly MenuNode[], depth: number) => {
    for (const n of nodes) {
      out.push({ node: n, depth });
      if (!shut?.(n.key)) walk(n.kids, depth + 1);
    }
  };
  walk(org, 0);
  return out;
}

/** A teammate's view address as a key, whether the address came encoded or not. */
export const viewKey = (to: string): string => decodePart(to);

/** The rail's Recent order: every teammate once, the latest you wrote with (`dms`, by actor id) or opened (`seen`, by
    view address) first, then the rest in the org chart's order. */
export function recentMates(org: readonly MenuNode[], dms: ReadonlyMap<string, number>, seen: Readonly<Record<string, number>>): MenuMate[] {
  const mates: MenuMate[] = [];
  const ids = new Set<string>();
  for (const { node } of flatOrg(org)) {
    if (node.kind !== 'mate' || ids.has(node.mate.id)) continue;
    ids.add(node.mate.id);
    mates.push(node.mate);
  }
  const at = (m: MenuMate) => Math.max(dms.get(m.id) ?? 0, seen[viewKey(m.to)] ?? 0);
  // a stable sort: teammates with no time keep the chart's order
  return mates.sort((a, b) => at(b) - at(a));
}
