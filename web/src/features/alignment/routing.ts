import type { QueryClient } from '@tanstack/react-query';
import { directoryQuery, meQuery } from '@/data';
import { goalsTreeQuery } from '@/features/company/routing';
import { latestUpdatesQuery } from '@/features/threads/routing';
import { allPlansQuery } from './queries';

export { allPlansQuery } from './queries';

/* What /alignment reads before its code loads, and its address: no components here (the first load imports this file
   through the routes). */

export interface AlignmentSearch {
  /** The update open beside its author. */
  open?: string;
  /** All of the chart; My team when left out. */
  scope?: 'all';
  /** Only teammates with a yellow or red goal. */
  status?: 'at_risk';
  /** Search: teammates, goal titles, update words. */
  q?: string;
  /** A goal to show: its row comes into view, marked. */
  goal?: string;
}

const text = (v: unknown, max = 200) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : undefined);

/** `?open=` (or an old link's `?update=`), `?scope=all`, `?status=at_risk`, `?q=`, `?goal=`; `?day=` and anything else
    is dropped. */
export function alignmentSearch(s: Record<string, unknown>): AlignmentSearch {
  const out: AlignmentSearch = {};
  const open = text(s.open) ?? text(s.update);
  if (open) out.open = open;
  if (s.scope === 'all') out.scope = 'all';
  if (s.status === 'at_risk') out.status = 'at_risk';
  const q = text(s.q, 120);
  if (q) out.q = q;
  const goal = text(s.goal);
  if (goal) out.goal = goal;
  return out;
}

/** Where an old Updates address lands: Alignment, with the update it named open. */
export const fromUpdates = (s: Record<string, unknown>): AlignmentSearch => {
  const open = text(s.open) ?? text(s.update);
  return open ? { open } : {};
};

/** Where an old Goals address lands: Alignment, with the goal it named open. */
export function fromGoals(panel: string | undefined): { to: '/alignment'; search: AlignmentSearch } {
  const goal = panel?.startsWith('goal:') ? panel.slice('goal:'.length) : undefined;
  return { to: '/alignment', search: goal ? { goal } : {} };
}

/** The goal tree is the page, and who is signed in decides which rows have an Add line: drawn before that is known,
    every row grew when it came. Updates, plans and the directory load alongside. */
export async function loadAlignment(qc: QueryClient) {
  void qc.prefetchQuery(latestUpdatesQuery);
  void qc.prefetchQuery(allPlansQuery);
  void qc.prefetchQuery(directoryQuery);
  await Promise.all([qc.ensureQueryData(goalsTreeQuery), qc.ensureQueryData(meQuery).catch(() => undefined)]);
}
