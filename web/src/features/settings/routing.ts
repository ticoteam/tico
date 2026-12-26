import type { QueryClient } from '@tanstack/react-query';
import { usageQuery, type UsageRange } from './queries';

// What the routes and the shell use before a page's code loads: the sections, the first reads and Tico support's
// access line. No components here: the first load imports this file, and a page comes through exports.ts.
export { SECTION_IDS, STATUS_VIEWS, isSection, isStatusView, type SectionId, type StatusView } from './sections';
export { firstMenu, loadSection } from './main';
export { isApiKey, providerReady, uncheckedKey } from './providerStatus';
export { poolsQuery, pooledIds, accessQuery, addSubscription, billingQuery, cloudMachinesQuery, providersQuery, saveOpenRouter, subscriptionsQuery, supportAccessQuery, type BillingView, type SignInKind, type SupportAccessView } from './queries';

/** A bot's own spending limits, by the period each caps (PUT /api/v2/usage/limits/{bot} `<period>_usd`). */
export const LIMIT_PERIODS = ['per_30m', 'hourly', 'daily', 'weekly', 'monthly'] as const;
export type LimitPeriod = (typeof LIMIT_PERIODS)[number];

export interface UsageSearch {
  view?: 'limits';
  range?: UsageRange;
  by?: 'model';
  open?: string;
  /** With `open` an agent: its limit for this period, open to change (a hold's Fix, tico/feed.ts limitHref). */
  limit?: LimitPeriod;
}

/** For the route's loader: the spend view's first read. Never throws. Read before, it draws from the cache at once;
    gone stale, it is read again behind the page. */
export function loadUsage(qc: QueryClient, { range = '7d', by }: UsageSearch) {
  // Start the chart with the figures so it can load while the route is opening.
  void qc.prefetchQuery(usageQuery(range, 'day'));
  return qc.ensureQueryData({ ...usageQuery(range, by === 'model' ? 'model' : 'bot'), revalidateIfStale: true }).then(
    () => undefined,
    () => undefined,
  );
}
