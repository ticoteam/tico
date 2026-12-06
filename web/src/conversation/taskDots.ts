import type { DotTask } from './queries';
import type { ChatMessage } from './types';

/** Whether a set keeps a task: a person's (Tico's dots) leaves out the ones they hold; unowned ones stay. */
const kept = (t: DotTask, who: string) => !who.startsWith('human:') || t.owner_id !== who;

const time = (at: string | null | undefined) => (at ? Date.parse(at) : NaN);

/** One row per task across the role lists: the newest copy of each, then only those with the given status (an older
    open copy in one list never outlives a newer done copy in another). */
function merged(lists: readonly (readonly DotTask[] | undefined)[], who: string, status: string): DotTask[] {
  const byId = new Map<string, DotTask>();
  for (const list of lists)
    for (const t of list ?? []) {
      if (!kept(t, who)) continue;
      const held = byId.get(t.id);
      if (!held || time(t.updated_at) > time(held.updated_at)) byId.set(t.id, t);
    }
  return [...byId.values()].filter((t) => t.status === status);
}

/** The open tasks, the only ones a dot may go on, so a row patched to done never shows a dot and a ✓ line at once. */
export const openOf = (lists: readonly (readonly DotTask[] | undefined)[], who: string) => merged(lists, who, 'open');

/** The tasks that get a dot: only the ones waiting on the viewer (one mark, one meaning), newest change first, then id.
    Running, stale and someone else's turn show only inside the task. */
export function yourTurn(rows: readonly DotTask[], needs: ReadonlySet<string>): DotTask[] {
  return rows.filter((t) => needs.has(t.id)).sort((a, b) => time(b.updated_at) - time(a.updated_at) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}

export const DOT_PX = 8;
export const GAP_PX = 4;
/** Room the "+N" takes beside the dots. */
const MORE_PX = 28;
/** Spots on a line while the head's width is not measured yet. */
const UNMEASURED = 10;

/** How the dots fill `width` (null: not measured yet): one line, then two; when both are full, the last spot gives
    way to "+N". No room at all still shows a dot or two, never more. */
export function fit(n: number, width: number | null): { lines: 1 | 2; shown: number; more: number } {
  const per = (w: number | null) => (w === null ? UNMEASURED : Math.max(1, Math.floor((Math.max(0, w) + GAP_PX) / (DOT_PX + GAP_PX))));
  const cols = per(width);
  if (n <= cols) return { lines: 1, shown: n, more: 0 };
  if (n <= cols * 2) return { lines: 2, shown: n, more: 0 };
  const shown = Math.max(1, per(width === null ? null : width - MORE_PX) * 2 - 1);
  return { lines: 2, shown, more: n - shown };
}

/** How long ago, short: "now", "45s", "12m", "3h", "2d". */
export function ageOf(at: string | null | undefined, now: number): string {
  const s = Math.floor((now - time(at)) / 1000);
  if (!Number.isFinite(s) || s < 10) return 'now';
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86_400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86_400)}d`;
}

/* The lines doneLines made, by the object itself: a stored message's refs can say `done: true` too (the message API
   takes refs as sent), and only these are finished tasks a chat may fold into "N tasks done". */
const made = new WeakSet<ChatMessage>();

/** Whether a row is a finished task's ✓ line from the task lists (doneLines), not a message that looks like one. */
export const isDoneLine = (m: ChatMessage) => made.has(m);

/** The finished tasks as ✓ lines among the chat's messages, each at when it finished. */
export function doneLines(lists: readonly (readonly DotTask[] | undefined)[], who: string): ChatMessage[] {
  return merged(lists, who, 'done').map((t) => {
    const line: ChatMessage = { id: `done:${t.id}`, created_at: t.done_at ?? t.updated_at, body: '', refs: { did: t.title, done: true, task: t.id } };
    made.add(line);
    return line;
  });
}
