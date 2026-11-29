import type { DotTask } from './queries';
import type { ChatMessage } from './types';

/** A dot's look, in priority order: waits on the viewer (amber), the agent is running on it (pulsing blue), untouched
    past the stale hours (hollow grey), open (blue). */
export type DotKind = 'ask' | 'run' | 'stale' | 'open';

/** The team rule's default (team_rules.NUMBERS task_stale_hours) while the config does not say. */
export const STALE_HOURS = 6;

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

/** The tasks that get a dot: open ones only, so a row patched to done never shows a dot and a ✓ line at once. */
export const openOf = (lists: readonly (readonly DotTask[] | undefined)[], who: string) => merged(lists, who, 'open');

export function dotOf(t: DotTask, needs: ReadonlySet<string>, now: number, staleMs: number): DotKind {
  if (needs.has(t.id)) return 'ask';
  if (t.turn?.running) return 'run';
  // stale from the moment the timer for it fires (nextStale), not a tick later
  if (now - time(t.updated_at) >= staleMs) return 'stale';
  return 'open';
}

/** Needs you first, then the newest change, then id. */
export function ordered(rows: readonly DotTask[], needs: ReadonlySet<string>): DotTask[] {
  return [...rows].sort(
    (a, b) => Number(needs.has(b.id)) - Number(needs.has(a.id)) || time(b.updated_at) - time(a.updated_at) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0),
  );
}

/** When the next of these goes stale; null for none. One timer waits for it. */
export function nextStale(rows: readonly DotTask[], now: number, staleMs: number): number | null {
  let next: number | null = null;
  for (const t of rows) {
    const at = time(t.updated_at) + staleMs;
    if (at > now && (next === null || at < next)) next = at;
  }
  return next;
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

/** The finished tasks as ✓ lines among the chat's messages, each at when it finished. */
export function doneLines(lists: readonly (readonly DotTask[] | undefined)[], who: string): ChatMessage[] {
  return merged(lists, who, 'done').map((t) => ({
    id: `done:${t.id}`,
    created_at: t.done_at ?? t.updated_at,
    body: '',
    refs: { did: t.title, done: true, task: t.id },
  }));
}
