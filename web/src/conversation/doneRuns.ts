import { dayKey, dayLabel } from './dates';

/* An agent's chat folds a run of its finished tasks (✓ lines with nothing else between them: no message, ask, open
   task) into one line, "N tasks done · <first day> – <last day>", that opens in place to the rows. A run of one or two
   stays as it is. The day breaks inside a run go (its range covers them); the break before something else stays. */

/** The fewest ✓ lines that fold. */
export const FOLD_AT = 3;

/** A day break in the list (Conversation's `day` item); the "New" line (`isNew`) is never part of a run. */
type DayItem = { k: 'day'; key: string; label: string; isNew: boolean };
/** A ✓ line (Conversation's `did` item), at `at`. `task`: a finished task's line from the chat's own task lists
    (taskDots.ts doneLines, `isDoneLine`), never one a stored message carries, so no message can fold behind
    "N tasks done". */
type DidItem = { k: 'did'; key: string; task?: boolean; at?: string };

/** One folded run: how many, its days in words, the finished tasks' lines (`rows`), and what it opens to (`body`: those
    lines with the day breaks between them, and the first day's too when it spans days). */
export interface DoneRun<T> {
  k: 'done-run';
  key: string;
  n: number;
  label: string;
  rows: T[];
  body: T[];
}

type Base = { k: string; key: string };

const isBreak = (it: Base): it is DayItem => it.k === 'day' && !(it as Partial<DayItem>).isNew;
const isDone = (it: Base): it is DidItem => it.k === 'did' && (it as Partial<DidItem>).task === true;

/** "today", "yesterday" or "Tue, Nov 17", as the day breaks say it, mid-line. */
const dayWords = (at: string | undefined, now: Date) => {
  const words = dayLabel(at, now);
  return words === 'Today' || words === 'Yesterday' ? words.toLowerCase() : words;
};

/** A run's days: one day alone, else its first and last. */
export function runDays(first: string | undefined, last: string | undefined, now = new Date()): string {
  const from = dayWords(first, now);
  if (!last || dayKey(first) === dayKey(last)) return from;
  return `${from} – ${dayWords(last, now)}`;
}

/** The list with each run of FOLD_AT or more finished tasks as one `done-run` item. */
export function foldDoneRuns<T extends Base>(items: readonly T[], now = new Date()): (T | DoneRun<T>)[] {
  const out: (T | DoneRun<T>)[] = [];
  let i = 0;
  while (i < items.length) {
    // a run starts at a ✓ line, or at the day break right before one
    let first = i;
    while (first < items.length && isBreak(items[first]!)) first++;
    if (first >= items.length || !isDone(items[first]!)) {
      out.push(items[i]!);
      i++;
      continue;
    }
    // it goes on over ✓ lines and day breaks; a day break at its end belongs to what follows
    let end = first;
    while (end < items.length && (isDone(items[end]!) || isBreak(items[end]!))) end++;
    while (end > first && isBreak(items[end - 1]!)) end--;
    const span = items.slice(i, end);
    const rows = span.filter(isDone) as (T & DidItem)[];
    if (rows.length < FOLD_AT) {
      out.push(...span);
      i = end;
      continue;
    }
    const spansDays = dayKey(rows[0]!.at) !== dayKey(rows.at(-1)!.at);
    const body = spansDays ? span : span.slice(span.indexOf(rows[0]!));
    out.push({ k: 'done-run', key: `run:${rows[0]!.key}`, n: rows.length, label: runDays(rows[0]!.at, rows.at(-1)!.at, now), rows, body });
    // what follows on the run's last day keeps that day's break, which the run took
    const lastBreak = span.findLast(isBreak) as T | undefined;
    const next = items[end];
    if (lastBreak && next && !isBreak(next)) out.push(lastBreak);
    i = end;
  }
  return out;
}
