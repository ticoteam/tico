import type { Stage } from '@/features/tasks/routing';
import { CHAT, DETAILS } from './model';
import type { TaskData } from './queries';

/* The open task's shell (paradigms v3.2, task view): two tabs, Comments and Details, and a preview sheet over Comments
   for one of its pages, files or emails. Plain rules the task's page, its modal and their tests read. */

/** Comments, the task's tab with no word in the address: the name never reaches it, so a page called "Comments"
    keeps its own slug. */
export const COMMENTS = 'comments';

export type View = typeof COMMENTS | typeof DETAILS;

/** What the address's `tab` opens: Details by its name; nothing, or the chat (an old link), Comments; any other slug
    (a page, a file, an email: an old tab link, or Review on what waits on the person) Comments with that thing in the
    preview sheet over it. */
export function viewOf(tab: string | undefined): { view: View; preview?: string } {
  if (tab === DETAILS) return { view: DETAILS };
  if (!tab || tab === CHAT) return { view: COMMENTS };
  return { view: COMMENTS, preview: tab };
}

const weekday = new Intl.DateTimeFormat('en-US', { weekday: 'short' });

/** The crumb's stage slot: the stage while the task is open, else its state ("Snoozed · Mon", "✓ Done", "Closed").
    A snooze with no wake time (waiting for a reply) is plain "Snoozed". */
export function stageSlot(t: Pick<TaskData, 'status' | 'stage' | 'snoozed' | 'snooze'>): string {
  if (t.status === 'done') return '✓ Done';
  if (t.status !== 'open') return 'Closed';
  if (t.snoozed) {
    const until = t.snooze?.until ? new Date(t.snooze.until) : null;
    return until && !Number.isNaN(until.getTime()) ? `Snoozed · ${weekday.format(until)}` : 'Snoozed';
  }
  return t.stage?.name ?? 'No stage';
}

/** The stages Back and Next step to: the work stage before and after the task's own. Side stages are never a step;
    a task on a side stage, or done or closed, has neither. */
export function stepsOf(stages: readonly Stage[], t: Pick<TaskData, 'status' | 'stage_id'>): { back: Stage | null; next: Stage | null } {
  const work = stages.filter((s) => !s.side);
  const at = t.status === 'open' ? work.findIndex((s) => s.id === t.stage_id) : -1;
  if (at < 0) return { back: null, next: null };
  return { back: work[at - 1] ?? null, next: work[at + 1] ?? null };
}

/** A pipeline of one work stage has nothing to move between: its sheet shows only Done and Close. */
export const singleStage = (stages: readonly Stage[]): boolean => stages.filter((s) => !s.side).length <= 1 && !stages.some((s) => s.side);

/** The tags written at the head of a title ("(B) (SHIP ASAP) – Turn on web Sentry"): each `(…)` group before the words,
    to show as labels. Square-bracket ids stay in the title. */
export function titleTags(title: string): string[] {
  const head = /^\s*(?:\p{Extended_Pictographic}️?\s*)?((?:\([^()]{1,40}\)\s*)+)/u.exec(title)?.[1] ?? '';
  return [...head.matchAll(/\(([^()]+)\)/g)].map((m) => m[1]!.trim()).filter(Boolean);
}
