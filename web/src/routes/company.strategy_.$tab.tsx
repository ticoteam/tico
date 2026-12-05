import { createFileRoute, notFound, redirect } from '@tanstack/react-router';
import { fromGoals } from '@/features/alignment/routing';
import { StrategyPage } from '@/features/company/exports';
import { loadStrategy, marketSearch, strategySearch, STRATEGY_TABS, strategyTab } from '@/features/company/routing';
import { pageSearch } from '@/lib';

/* Strategy's other tabs: Org, Budget, Brand. Strategy itself is /company/strategy. The old Goals tab lands on
   Alignment, or on Growth for a KPI it had open; the old Market tab on Market, with its panel. */
export const Route = createFileRoute('/company/strategy_/$tab')({
  validateSearch: strategySearch,
  beforeLoad: ({ params, search }) => {
    if (params.tab === 'goals') throw redirect({ ...fromGoals(search.panel), replace: true });
    if (params.tab === 'market') throw redirect({ to: '/company/market', search: marketSearch(search), replace: true });
    if (params.tab === 'strategy' || !(STRATEGY_TABS as readonly string[]).includes(params.tab)) throw notFound();
  },
  loader: ({ params, context: { queryClient } }) => loadStrategy(queryClient, strategyTab(params.tab)),
  component: StrategyTabRoute,
});

function StrategyTabRoute() {
  const { tab } = Route.useParams();
  return <StrategyPage tab={strategyTab(tab)} search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
