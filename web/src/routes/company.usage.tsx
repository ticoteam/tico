import { createFileRoute, redirect } from '@tanstack/react-router';
import { UsagePage } from '@/features/settings/exports';
import { LIMIT_PERIODS, loadUsage, type LimitPeriod, type UsageSearch } from '@/features/settings/routing';
import { pageSearch } from '@/lib';

const RANGES = ['today', '7d', '30d', 'month'] as const;
type Range = (typeof RANGES)[number];

/* `/company/usage`: spend charts; legacy `?view=limits` redirects cleanly to `/limits`. */
export const Route = createFileRoute('/company/usage')({
  validateSearch: (raw: Record<string, unknown>): UsageSearch => ({
    ...(raw.view === 'limits' ? { view: 'limits' as const } : {}),
    ...(RANGES.includes(raw.range as Range) ? { range: raw.range as Range } : {}),
    ...(raw.by === 'model' ? { by: 'model' as const } : {}),
    ...(typeof raw.open === 'string' && raw.open ? { open: raw.open } : {}),
    ...(LIMIT_PERIODS.includes(raw.limit as LimitPeriod) ? { limit: raw.limit as LimitPeriod } : {}),
  }),
  beforeLoad: ({ search }) => {
    if (search.view !== 'limits') return;
    const scope = search.open
      ? search.open === 'pool:company'
        ? undefined
        : search.open.startsWith('pool:')
          ? `team:${search.open.slice(5)}`
          : `bot:${search.open}`
      : undefined;
    const edit = search.open
      ? search.open === 'pool:company'
        ? 'ai_company_pool'
        : search.open.startsWith('pool:')
          ? 'ai_team_pool'
          : 'ai_agent'
      : undefined;
    throw redirect({
      to: '/limits',
      search: {
        ...(scope ? { scope } : {}),
        ...(edit ? { edit } : {}),
        ...(search.limit ? { period: search.limit } : {}),
      },
      replace: true,
    });
  },
  loaderDeps: ({ search }) => ({ view: search.view, range: search.range, by: search.by }),
  loader: ({ deps, cause, context: { queryClient } }) => {
    if (cause === 'stay' && deps.view !== 'limits') return;
    return loadUsage(queryClient, deps);
  },
  component: UsageRoute,
});

function UsageRoute() {
  return <UsagePage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
