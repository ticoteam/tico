import { createFileRoute, notFound, redirect } from '@tanstack/react-router';
import { fromGoals } from '@/features/alignment/routing';
import { BrandPage } from '@/features/company/exports';
import { loadStrategy, marketSearch, strategySearch } from '@/features/company/routing';
import { pageSearch } from '@/lib';

/* Strategy's other tab: Brand. Strategy itself is /company/strategy. Old tabs pass on with the shell's words (a
   thread's chat beside it, an open task): Goals to Alignment, or to Strategy's numbers for a KPI it had open; Market
   to Market, with its panel; Org to Alignment, where the team chart is. */
export const Route = createFileRoute('/company/strategy_/$tab')({
  validateSearch: strategySearch,
  beforeLoad: ({ params, search }) => {
    // Strategy's own words stay behind; the shell's come along.
    const { panel: _p, v: _v, edit: _e, ...shell } = search as Record<string, unknown>;
    if (params.tab === 'goals') {
      const to = fromGoals(search.panel);
      throw redirect({ to: to.to, search: { ...shell, ...to.search } as never, replace: true });
    }
    if (params.tab === 'market') throw redirect({ to: '/company/market', search: { ...shell, ...marketSearch(search) } as never, replace: true });
    if (params.tab === 'org') throw redirect({ to: '/alignment', search: shell as never, replace: true });
    if (params.tab !== 'brand') throw notFound();
  },
  loader: ({ context: { queryClient } }) => loadStrategy(queryClient, 'brand'),
  component: Brand,
});

function Brand() {
  return <BrandPage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
