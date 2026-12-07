// The desktop's desk: what the address puts where. Pure: the desk (Desk.tsx) and the Team page (Team.tsx) draw from these.
import type { MenuNode } from '@/shell/Menu';

const parts = (path: string) => path.replace(/^\/next(?=\/|$)/, '').split('/').filter(Boolean);

/** The rail page an address belongs to (its first part), whose Workspace maximize the person keeps; '' at the root. */
export const railPage = (path: string): string => parts(path)[0] ?? '';

/** The Inbox open in the Workspace: the dock's Inbox lit, no rail icon. */
export const isInbox = (path: string): boolean => railPage(path) === 'inbox';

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

/** The org chart's rows top to bottom, each with its depth (the chart draws every row, none folded). */
export function flatOrg(org: readonly MenuNode[]): { node: MenuNode; depth: number }[] {
  const out: { node: MenuNode; depth: number }[] = [];
  const walk = (nodes: readonly MenuNode[], depth: number) => {
    for (const n of nodes) {
      out.push({ node: n, depth });
      walk(n.kids, depth + 1);
    }
  };
  walk(org, 0);
  return out;
}
