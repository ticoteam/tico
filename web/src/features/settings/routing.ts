import type { QueryClient } from '@tanstack/react-query';
import { limitsQuery, usageQuery, type UsageRange } from './queries';

// What the routes and the shell use before a page's code loads: the sections, the first reads and Tico support's
// access line. No components here: the first load imports this file, and a page comes through exports.ts.
export { SECTION_IDS, isSection, type SectionId } from './sections';
export { loadSection } from './main';
export { providerReady } from './providerStatus';
export { accessQuery, addSubscription, billingQuery, subscriptionsQuery, supportAccessQuery, type BillingView, type SignInKind, type SupportAccessView } from './queries';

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

/** For the route's loader: the view's first read. Never throws. Read before, it draws from the cache at once; gone
    stale, it is read again behind the page. */
export function loadUsage(qc: QueryClient, { view, range = '7d', by }: UsageSearch) {
  // Start the chart with the figures so it can load while the route is opening.
  if (view !== 'limits') void qc.prefetchQuery(usageQuery(range, 'day'));
  return (view === 'limits'
    ? qc.ensureQueryData({ ...limitsQuery, revalidateIfStale: true })
    : qc.ensureQueryData({ ...usageQuery(range, by === 'model' ? 'model' : 'bot'), revalidateIfStale: true })
  ).then(
    () => undefined,
    () => undefined,
  );
}
