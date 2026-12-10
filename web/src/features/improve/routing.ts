/* What /improve reads before its code loads, and its address: no components here. */

export interface ImproveSearch {
  /** The node whose inspector is open on the org chart, as `kind:id`. */
  node?: string;
  /** An old address for the changes waiting: the queue, which is the page's first view now. */
  queue?: true;
  /** The queue of suggestions (the default) or the org chart. A `node` with no view opens the chart. */
  view?: 'queue' | 'chart';
  /** The queue's filter: waiting (the default), applied, or every suggestion. */
  show?: 'applied' | 'all';
}

const text = (v: unknown, max = 200) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : undefined);

/** `?node=`, `?queue=1`, `?view=` and `?show=`; anything else is dropped. */
export function improveSearch(s: Record<string, unknown>): ImproveSearch {
  const out: ImproveSearch = {};
  const node = text(s.node);
  if (node) out.node = node;
  if (s.queue === true || s.queue === 1 || s.queue === '1' || s.queue === 'true') out.queue = true;
  if (s.view === 'queue' || s.view === 'chart') out.view = s.view;
  if (s.show === 'applied' || s.show === 'all') out.show = s.show;
  return out;
}

export { improvePendingQuery, loadImprove } from './queries';
