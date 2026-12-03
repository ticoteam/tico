import type { DotTask } from '@/conversation/queries';
import type { AskLine } from './AskStrip';

/* Tico's tracker (tico-tracker-moments i2, picks 1 and 2): what waits on the person (amber, first, For you's own lines)
   and the open tasks they asked for that someone else is on (a green ring each, after). The list under it sorts by
   who is on each row, so the person sees who has what. Plain functions: AskStrip.tsx draws them. */

/** amber: waits on the person; on: someone else is on it. */
export type TrackKind = 'ask' | 'on';

/** One of the tracker's dots: its key (an ask's line, or `t:<task id>`), its kind and, for a task, its id and when it
    was made (a new task's dot gets the laser). */
export interface TrackDot {
  key: string;
  kind: TrackKind;
  task?: string;
  made?: string;
}

/** One row of the list: an ask line, or a followed task with its title. `worker` is whoever is on it (the task's
    holder, or who asks); `at` its last change. */
export interface TrackRow {
  key: string;
  kind: TrackKind;
  task?: string;
  worker: string | null;
  line: string;
  at: string;
  href: string | null;
  /** An agent's turn on it runs now: the face's green arc. */
  running?: boolean;
  /** The ask line it was made from (to open it as the strip always has). */
  ask?: AskLine;
}

const time = (at: string | null | undefined) => (at ? Date.parse(at) : NaN);
const newest = (a: DotTask, b: DotTask) => (time(b.updated_at) || 0) - (time(a.updated_at) || 0) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);

/** The open tasks Tico follows for the person that no amber line already names (and none snoozed), newest change first:
    someone else's turn, or running. `tasks` are the ones they asked for (useOpenTasks); only those someone holds, and
    not `me`, are someone else's work. */
export function followed(tasks: readonly DotTask[], lines: readonly AskLine[], me: string): DotTask[] {
  const asked = new Set(lines.map((l) => l.task).filter(Boolean));
  return tasks.filter((t) => t.status === 'open' && !!t.owner_id && t.owner_id !== me && !t.snoozed && !asked.has(t.id)).sort(newest);
}

/** The dots: one amber per line, in For you's order, then one green ring per followed task. */
export function trackDots(lines: readonly AskLine[], on: readonly DotTask[]): TrackDot[] {
  return [
    ...lines.map((l): TrackDot => ({ key: l.key, kind: 'ask', ...(l.task && { task: l.task }) })),
    ...on.map((t): TrackDot => ({ key: `t:${t.id}`, kind: 'on', task: t.id, ...(t.created_at && { made: t.created_at }) })),
  ];
}

const taskHref = (t: DotTask) => `/task/${t.number ?? encodeURIComponent(t.id)}`;

/** The list's rows before sorting: the asks as the strip words them, then each followed task by its title. */
export function trackRows(lines: readonly AskLine[], on: readonly DotTask[]): TrackRow[] {
  return [
    ...lines.map((l): TrackRow => ({ key: l.key, kind: 'ask', ...(l.task && { task: l.task }), worker: l.who, line: l.line, at: l.since, href: l.href, ask: l })),
    ...on.map(
      (t): TrackRow => ({
        key: `t:${t.id}`,
        kind: 'on',
        task: t.id,
        worker: t.owner_id ?? null,
        line: t.title,
        at: t.updated_at,
        href: taskHref(t),
        ...(t.turn?.running && { running: true }),
      }),
    ),
  ];
}

/**
 * Sorted by who is on it: what waits on the person first (today's rule), then the rest; inside each, a worker's rows
 * together (no one, such as Tico's own Confirm card or an unowned task, counts as one), workers in the order their
 * first row came: For you's order for asks, the newest change for the rest. Rows keep their order inside a worker's.
 */
export function byWorker(rows: readonly TrackRow[]): TrackRow[] {
  const out: TrackRow[] = [];
  for (const kind of ['ask', 'on'] as const) {
    const runs = new Map<string, TrackRow[]>();
    for (const r of rows) {
      if (r.kind !== kind) continue;
      const k = r.worker ?? '';
      const run = runs.get(k);
      if (run) run.push(r);
      else runs.set(k, [r]);
    }
    for (const run of runs.values()) out.push(...run);
  }
  return out;
}

/** Tomorrow at 8:00 in the person's own time: where a swipe left snoozes a row until (For you's swipe does the same). */
export function tomorrowMorning(now = new Date()): string {
  const at = new Date(now);
  at.setDate(at.getDate() + 1);
  at.setHours(8, 0, 0, 0);
  return at.toISOString();
}

/** How far a swipe goes before letting go does it. */
export const SWIPE_PX = 90;

/** What letting go of a swipe `dx` px across does: done (right), tomorrow (left, where the row has it), or nothing. */
export function swipeEnd(dx: number, has: { right: boolean; left: boolean }): 'right' | 'left' | null {
  if (dx >= SWIPE_PX && has.right) return 'right';
  if (dx <= -SWIPE_PX && has.left) return 'left';
  return null;
}
