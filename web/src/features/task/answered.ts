import { needsYouLeft } from '@/features/tasks/routing';
import { holdList } from '@/lib';

/* An answer the person gave (Approve, Request changes, a hold decided, a Release): the open task's page hears it and
   decides whether to stay, on what still waits on them there, or to close, back to where the task was opened from. One
   page is open at a time, so one listener. */

/** What the page hears: the task answered, and whether Needs you, as read when the person acted, still names it for
    something besides this answer (a second ask, paid shots to reconcile). Read then, so a read of Needs you that
    lands while the answer is sent never decides it. */
export type Answered = { task: string; more: boolean };
type Hand = (a: Answered | null) => void;
const hands = new Set<Hand>();
let given: Answered | null = null;

/** The open task's page listens while it is drawn; the returned function stops it. */
export function onAnswered(h: Hand): () => void {
  hands.add(h);
  return () => {
    hands.delete(h);
  };
}

/** Said once the server took the answer. Consumes `given` when no explicit answer is passed so stale state is not replayed. */
export const answered = (a?: Answered | null): void => {
  const value = a === undefined ? given : a;
  if (a === undefined) given = null;
  for (const h of [...hands]) h(value);
};

/** Said as the person gives an answer to `wait` on `task` (null: all that waits there, as a review's last hold or a
    Release), before it is sent: what else Needs you has them do there is read now, and the list beside the task keeps
    the order it has now, so the row below the task stays the one below it whatever the answer moves. */
export const answering = (task: string, wait: string | null): Answered => {
  given = { task, more: needsYouLeft(task, wait).length > 0 };
  holdList();
  for (const h of starting) h(task);
  return given;
};

const starting = new Set<(task: string) => void>();

/** Hears each answer as it starts, on the task it answers: an open task's page leaves what follows it to `onAnswered`
    from then on. The returned function stops it. */
export function onAnswering(h: (task: string) => void): () => void {
  starting.add(h);
  return () => void starting.delete(h);
}
