// Whether a task's page, as it opens, may take a read of the task as its fresh read: only the read that resolved this
// opening (a click), never one read ahead of it (a hover's), which shows at once while the page reads it again.
// Each mark takes the next number of one counter, so "after" compares what happened in order, not by the clock.

/** How recent the opening's read must be for its page to take it instead of reading the task again. */
const FRESH_MS = 5_000;

let tick = 0;
const reads = new Map<string, { n: number; landed: number; at: number }>();
const moved = new Map<string, number>();
// An opening under way, by the address it names (`#412` or an id), and the one each task took.
const opening = new Map<string, number>();
const openedAt = new Map<string, number>();

/** A read of the task starts: the number it is marked with once it lands (`readLanded`). */
export const readStarts = (): number => ++tick;

/** The read numbered `n`, of the address `ref`, landed with the task `id`. An opening of that address under way takes
    it before anything draws from it. */
export function readLanded(id: string, n: number, ref: string): void {
  const landed = ++tick;
  if (n > (reads.get(id)?.n ?? 0)) reads.set(id, { n, landed, at: Date.now() });
  const from = opening.get(ref);
  if (from !== undefined) openedAt.set(id, from);
}

/** An opening of the address `ref` starts (a click, not a read ahead): reads that land from now on are its own. */
export const openingStarts = (ref: string): void => void opening.set(ref, ++tick);

/** The opening of `ref` resolved to the task `id` (from a read, or a copy already held). */
export function openingTook(ref: string, id: string): void {
  const from = opening.get(ref);
  if (from === undefined) return;
  openedAt.set(id, from);
  opening.delete(ref);
}

/** The task changed (a stream event about it) or its page closed: a read that started before this is no longer the
    page's fresh read, since what it missed reaches no copy the page would show, and the opening it served is over. */
export function taskMoved(id: string): void {
  moved.set(id, ++tick);
  openedAt.delete(id);
}

/** Whether the task's newest read is its opening's own (landed after it started), started after anything moved the
    task, and landed a moment ago. */
export function readJustNow(id: string | undefined): boolean {
  const read = id ? reads.get(id) : undefined;
  const from = id ? openedAt.get(id) : undefined;
  return !!read && from !== undefined && read.landed > from && read.n > (moved.get(id!) ?? 0) && Date.now() - read.at < FRESH_MS;
}
