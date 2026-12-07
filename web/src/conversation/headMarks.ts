/* A head's task marks ("Tidy dots"), shared by Tico's strip (tico/AskStrip.tsx) and an agent's status dots
   (StatusDots.tsx): at most HEAD_MARKS right after the name, amber first (waits on you), then hollow rings (in
   progress), then a quiet "+N" for the live tasks past them. Nothing live, no marks. Plain functions: the heads draw
   them, and HeadList.tsx the list they open. */

/** The most marks a head shows: what waits on you fills them first. */
export const HEAD_MARKS = 5;
/** The most rows the list shows before its "N more" foot. */
export const LIST_ROWS = 10;
/** Work with no update for the company's `task_stale_hours` (GET /api/v2/config; 6 by default, as the server's) is
    stale: last in the list, dimmed. */
export const STALE_HOURS = 6;
export const staleMs = (hours: number | undefined) => (hours ?? STALE_HOURS) * 3_600_000;

/** A mark and the gap after it, the button's side padding, and the room "+N" takes. */
const MARK_PX = 8;
const GAP_PX = 4;
const PAD_PX = 16;
const MORE_PX = 32;

/** How many marks show for `n` live tasks in a head `width` wide (null: not measured yet): at most HEAD_MARKS, fewer
    when the head is narrow (room kept for "+N"), at least one. `pad` is the button's side padding inside that width
    (none for one whose padding hangs outside it, as an agent's status dots do). */
export function marksFor(n: number, width: number | null, pad = PAD_PX): number {
  const most = Math.min(n, HEAD_MARKS);
  if (width === null || most <= 0) return Math.max(0, most);
  const room = (w: number) => Math.floor((w - pad + GAP_PX) / (MARK_PX + GAP_PX));
  if (n <= HEAD_MARKS && room(width) >= n) return n;
  return Math.max(1, Math.min(most, room(width - MORE_PX)));
}

/** The "+N" after the marks: past 99 it stays "99+", so a long list never widens the head. */
export const moreText = (n: number): string => (n > 99 ? '99+' : `+${n}`);

const time = (at: string | null | undefined) => (at ? Date.parse(at) : NaN);

/** The list's order: what waits on you first, as given; then work, newest change first; stale work (no update for
    `stale` ms at `now`) last. */
export function headOrder<T extends { kind: 'wait' | 'work'; at: string }>(rows: readonly T[], now: number, stale = staleMs(undefined)): (T & { stale: boolean })[] {
  const wait = rows.filter((r) => r.kind === 'wait').map((r) => ({ ...r, stale: false }));
  const work = rows
    .filter((r) => r.kind === 'work')
    .map((r) => ({ ...r, stale: now - time(r.at) > stale }))
    .sort((a, b) => Number(a.stale) - Number(b.stale) || (time(b.at) || 0) - (time(a.at) || 0));
  return [...wait, ...work];
}

/** Tomorrow at 8:00 in the person's own time: where a row's Snooze puts it until (as Needs you's own swipe). */
export function tomorrowMorning(now = new Date()): string {
  const at = new Date(now);
  at.setDate(at.getDate() + 1);
  at.setHours(8, 0, 0, 0);
  return at.toISOString();
}
