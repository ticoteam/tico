/* What /improve reads before its code loads, and its address: no components here. */

export interface ImproveSearch {
  /** The node whose inspector is open, as `kind:id`. */
  node?: string;
  /** The `N changes` queue: every pending item, beside the chart. */
  queue?: true;
}

const text = (v: unknown, max = 200) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : undefined);

/** `?node=` and `?queue=1`; anything else is dropped. */
export function improveSearch(s: Record<string, unknown>): ImproveSearch {
  const out: ImproveSearch = {};
  const node = text(s.node);
  if (node) out.node = node;
  if (s.queue === true || s.queue === 1 || s.queue === '1' || s.queue === 'true') out.queue = true;
  return out;
}

export { improvePendingQuery, loadImprove } from './queries';
