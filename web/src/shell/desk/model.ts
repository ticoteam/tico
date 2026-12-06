// The chat-first desktop (tico-chat-first-t1.html, pass four): what the address puts where, and which teammates the
// open thread lights. Pure: the desk (Desk.tsx) and the Team column (Team.tsx) draw from these.
import type { MenuNode } from '@/shell/Menu';

/** Where a page opens beside Tico's chat: `wide` in place of the chat (Tasks, a call, Settings), `panel` as the 400px
    column on the right (every company page, Library, a doc, a teammate thread), `none` for the chat alone. */
export type DeskSlot = 'none' | 'panel' | 'wide';

/* the sections that open wide: a board, a list that is a workspace of its own, a call, the account's settings */
const WIDE = new Set(['tasks', 'needs-you', 'flow', 'roadmap', 'inbox', 'call', 'settings', 'tags']);

export function deskSlot(path: string): DeskSlot {
  const top = path.replace(/^\/next(?=\/|$)/, '').split('/').filter(Boolean)[0];
  if (!top) return 'none';
  return WIDE.has(top) ? 'wide' : 'panel';
}

/** The Inbox as the desk's mode: its deck in Tico's place. */
export const isInbox = (path: string): boolean => path.replace(/^\/next(?=\/|$)/, '').split('/').filter(Boolean)[0] === 'inbox';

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

/** How a row of the org chart shows: lit with its ping, half lit as the boss of someone lit, or dim. */
export type Light = { lit: Ping } | 'boss' | null;

/** Every row's light, by its key: the teammates pinged are lit, the one each reports to (the row above it in the tree)
    half lit unless lit itself; everyone else dim. */
export function lightsOf(org: readonly MenuNode[], pings: ReadonlyMap<string, Ping>): Map<string, Light> {
  const out = new Map<string, Light>();
  const walk = (nodes: readonly MenuNode[], boss: string | null) => {
    for (const n of nodes) {
      const ping = n.kind === 'mate' ? pings.get(n.mate.id) : undefined;
      out.set(n.key, ping ? { lit: ping } : null);
      // the boss's row came first (a row's reports hang under it): lit itself, it stays lit
      if (ping && boss && out.get(boss) === null) out.set(boss, 'boss');
      walk(n.kids, n.kind === 'mate' ? n.key : boss);
    }
  };
  walk(org, null);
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
