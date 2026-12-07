// The desktop's desk: what the address puts where. Pure: the desk (Desk.tsx) and the Team page (Team.tsx) draw from these.
import type { MenuMate, MenuNode } from '@/shell/Menu';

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

/** The pages under Company: the rail lights Company on each, and its strip of pages heads them. */
const COMPANY = new Set(['company', 'rules', 'calendar', 'library', 'alignment', 'improve', 'permissions', 'limits']);
export const isCompany = (path: string): boolean => COMPANY.has(railPage(path));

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
    closed task (cancelled) and a task with no owner ping no one. */
export function pingsOf(
  tasks: readonly { id: string; owner_id?: string | null; status: string }[],
  needs: ReadonlySet<string> | undefined,
): Map<string, Ping> {
  const out = new Map<string, Ping>();
  for (const t of tasks) {
    if (!t.owner_id) continue;
    const p: Ping | null = needs?.has(t.id) ? 'ask' : t.status === 'open' ? 'work' : t.status === 'done' ? 'done' : null;
    if (!p) continue;
    const had = out.get(t.owner_id);
    if (!had || RANK[p] > RANK[had]) out.set(t.owner_id, p);
  }
  return out;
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
export const viewKey = (to: string): string => {
  try {
    return decodeURIComponent(to);
  } catch {
    return to;
  }
};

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
