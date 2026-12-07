import type { DotTask } from '@/conversation/queries';
import type { AskLine } from './AskStrip';

/* Tico's tracker (tico-tracker-moments i2, pick 1): what waits on the person (amber, first, Needs you's own lines) and
   the open tasks they asked for that someone else is on (a hollow ring each, after). Plain functions: AskStrip.tsx
   draws them as "Tidy dots" (conversation/headMarks.ts), and the list in their order (HeadList). */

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
  /** An agent's turn on it runs now: the face's turning arc. */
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

/** The dots: one amber per line, in Needs you's order, then one hollow ring per followed task. */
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
