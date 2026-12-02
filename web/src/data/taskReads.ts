// Whether a task's page, as it opens, may take the read that resolved its address (or a hover's) as its fresh read.
// Each mark takes the next number of one counter, so "after" compares what happened in order, not by the clock.

/** How recent a read of the task its page takes as it opens, instead of reading it again. */
const FRESH_MS = 5_000;

let tick = 0;
const reads = new Map<string, { n: number; at: number }>();
const marks = new Map<string, number>();

/** A read of the task starts: the number it is marked with once it lands (`readLanded`). */
export const readStarts = (): number => ++tick;

/** The read numbered `n` landed with the task `id`. */
export function readLanded(id: string, n: number): void {
  if (n > (reads.get(id)?.n ?? 0)) reads.set(id, { n, at: Date.now() });
}

/** The task changed (a stream event about it) or its page closed: a read that started before this is no longer the
    page's fresh read, since what it missed reaches no copy the page would show. */
export const taskMoved = (id: string): void => void marks.set(id, ++tick);

/** Whether the task's newest read started after anything moved it, and landed a moment ago. */
export function readJustNow(id: string | undefined): boolean {
  const read = id ? reads.get(id) : undefined;
  return !!read && read.n > (marks.get(id!) ?? 0) && Date.now() - read.at < FRESH_MS;
}
