import type { QueryClient } from '@tanstack/react-query';
import { goalsTreeQuery } from '@/features/company/routing';
import { latestUpdatesQuery } from '@/features/threads/routing';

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
  /** The proposals that wait on the reader, beside the chart. */
  panel?: 'proposals';
}

const text = (v: unknown, max = 200) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : undefined);

/** `?open=` (or an old link's `?update=`), `?scope=all`, `?status=at_risk`, `?q=`, `?goal=`, `?panel=proposals`; `?day=`
    and anything else is dropped. */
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
  if (s.panel === 'proposals') out.panel = 'proposals';
  return out;
}

/** Where an old Updates address lands: Alignment, with the update it named open. */
export const fromUpdates = (s: Record<string, unknown>): AlignmentSearch => {
  const open = text(s.open) ?? text(s.update);
  return open ? { open } : {};
};

/** Where an old Goals address lands: a KPI, or Add KPI (`kpi-new:<goal>`, on that goal), opens on Strategy, where
    Growth's numbers are; a goal on Alignment. */
export function fromGoals(panel: string | undefined): { to: '/alignment'; search: AlignmentSearch } | { to: '/company/strategy'; search: { panel: string } } {
  if (panel && /^kpi(-edit|-place)?:\S+$/.test(panel)) return { to: '/company/strategy', search: { panel } };
  const fresh = panel && /^kpi-new(?::(\S*))?$/.exec(panel);
  if (fresh) return { to: '/company/strategy', search: { panel: fresh[1] ? `kpi-new:${fresh[1]}` : 'kpi-new' } };
  const goal = panel?.startsWith('goal:') ? panel.slice('goal:'.length) : undefined;
  return { to: '/alignment', search: goal ? { goal } : {} };
}

/** The goal tree is the page; the updates beside it say for themselves when they did not load. */
export function loadAlignment(qc: QueryClient) {
  void qc.prefetchQuery(latestUpdatesQuery);
  return qc.ensureQueryData(goalsTreeQuery);
}
