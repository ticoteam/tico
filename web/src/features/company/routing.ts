import type { QueryClient } from '@tanstack/react-query';
import { directoryQuery, firstRead, inTime } from '@/data';
import { floorQuery, mattersQuery, productsQuery, revenueQuery, riskQuery, risksQuery, ruleLinksQuery, spendQuery } from './queries';

// What the routes use before a page's code loads: the address checks and the first reads. No components here: the
// first load imports this file, and a page comes through exports.ts with its route.

const text = (v: unknown) => (typeof v === 'string' && v.length > 0 && v.length <= 200 ? v : undefined);

/** `?panel=`: a stage, a form, a product, a matter. */
export const panelSearch = (s: Record<string, unknown>): { panel?: string } => ({ panel: text(s.panel) });
/** Risk: `?risk=` opens one risk as its own page; `?panel=` a matter or the new-risk form. */
export const riskSearch = (s: Record<string, unknown>): { risk?: string; panel?: string } => ({ risk: text(s.risk), panel: text(s.panel) });

// What each page needs for its first paint, awaited: a read that fails is the router's fault (PageFault), a refusal
// its no-access state.
export function loadCompany(qc: QueryClient) {
  const floor = qc.ensureQueryData(floorQuery);
  void qc.prefetchQuery(revenueQuery);
  void qc.prefetchQuery(spendQuery);
  return floor;
}
// with the directory, so an owner is never first an id
export const loadProducts = (qc: QueryClient) => Promise.all([qc.ensureQueryData(productsQuery), inTime(firstRead(qc, directoryQuery), 1500)]);
export function loadRisk(qc: QueryClient, risk?: string): Promise<unknown> {
  if (risk) return qc.ensureQueryData(riskQuery(risk));
  // a live risk heads its open matters: read with it, so they never push the risks under them down
  return Promise.all([qc.ensureQueryData(risksQuery), inTime(firstRead(qc, mattersQuery('open')), 1500)]);
}
export const loadDisputes = (qc: QueryClient) => qc.ensureQueryData(mattersQuery('disputes'));
export const loadRuleLinks = (qc: QueryClient) => qc.ensureQueryData(ruleLinksQuery);

/** Goals' reads for the Alignment page, before its code loads. */
export { goalNeedsQuery, goalsTreeQuery } from './queries';
