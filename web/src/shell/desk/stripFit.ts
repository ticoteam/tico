/**
 * Which of a tab row's tabs show on a computer when the row is wider than its room: the first ones that fit, and the
 * open one in place of the last when it would be cut; the rest go under More at the row's end. Pure, so it is tested
 * without a browser; CompanyStrip measures and applies it.
 *
 * `widths` are the tabs' own widths, `gap` the room between two, `room` the row's width and `more` the More button's.
 * `on` is the open tab's index, or -1. Returns the indexes that show, in order.
 */
export function fitTabs(widths: readonly number[], gap: number, room: number, more: number, on: number): number[] {
  const all = widths.map((_, i) => i);
  const span = (ids: readonly number[]) => ids.reduce((sum, i) => sum + (widths[i] ?? 0), 0) + gap * Math.max(0, ids.length - 1);
  if (span(all) <= room) return all;
  const left = room - more - gap;
  let k = 0;
  while (k < widths.length && span(all.slice(0, k + 1)) <= left) k++;
  if (on < k) return all.slice(0, k);
  // the open tab is past the cut: it takes the place of as many as it needs
  while (k > 0 && span([...all.slice(0, k), on]) > left) k--;
  return [...all.slice(0, k), on];
}

/** Room kept ahead of the open tab when a phone's strip scrolls to bring it into view (same LEAD as pagekinds/tabFit). */
const SCROLL_LEAD = 40;

/** Target scrollLeft for a phone's horizontally scrollable tab strip, or null if already in place. */
export function scrollTabFor(
  row: { scrollLeft: number; clientWidth: number; scrollWidth: number },
  on: { left: number; right: number } | null,
): number | null {
  if (!on) return null;
  const max = Math.max(0, row.scrollWidth - row.clientWidth);
  const to = Math.min(max, Math.max(0, on.left - SCROLL_LEAD));
  return to === row.scrollLeft ? null : to;
}
