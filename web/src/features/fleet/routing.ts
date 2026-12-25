import type { QueryClient } from '@tanstack/react-query';
import { directoryQuery, meQuery } from '@/data';
import { allPlansQuery } from '@/features/alignment/routing';
import { goalsTreeQuery } from '@/features/company/routing';
import { latestUpdatesQuery } from '@/features/threads/routing';

/* What /fleet reads before it is drawn, and its address: no components here (the route tree imports this file). */

export interface FleetSearch {
  /** Group by goals; Org when left out. */
  by?: 'goals';
  /** Table layout; Graph when left out. */
  view?: 'table';
  /** Drilled-down person or goal id in Graph view; omitted for the default root. */
  focus?: string;
  /** Zoomed out to all roots ("All people" / "All goals") in Graph view. */
  scope?: 'all';
  /** Only yellow or red goals or teammates. */
  status?: 'at_risk';
  /** Search words. */
  q?: string;
}

const text = (v: unknown, max = 200) => {
  const s = typeof v === 'string' ? v : typeof v === 'number' && Number.isFinite(v) ? String(v) : '';
  return s.trim() ? s.slice(0, max) : undefined;
};

/** `?by=goals`, `?view=table`, `?focus=<id>` (or `?scope=all`), `?status=at_risk`, `?q=<words>`; defaults and anything
    else are dropped so default Home keeps a clean `/fleet` address. */
export function validateFleetSearch(raw: Record<string, unknown>): FleetSearch {
  const out: FleetSearch = {};
  if (raw.by === 'goals') out.by = 'goals';
  if (raw.view === 'table') out.view = 'table';
  const focus = text(raw.focus);
  if (focus) out.focus = focus;
  else if (raw.scope === 'all') out.scope = 'all';
  if (raw.status === 'at_risk') out.status = 'at_risk';
  const q = text(raw.q, 120);
  if (q) out.q = q;
  return out;
}

/** Home is drawn once, on the person's own card, with its teammates, goals, updates and plans: each changes the height of the cards. A read that
    failed does not hold the page: it has a Retry for each. */
export const loadHome = (qc: QueryClient) =>
  Promise.allSettled([qc.ensureQueryData(directoryQuery), qc.ensureQueryData(meQuery), qc.ensureQueryData(goalsTreeQuery), qc.ensureQueryData(latestUpdatesQuery), qc.ensureQueryData(allPlansQuery)]);
