import { createFileRoute } from '@tanstack/react-router';
import { strategyHead, StrategyRead, useNoStrategy } from '@/features/company/exports';
import { loadStrategy, strategySearch } from '@/features/company/routing';
import { GrowthPage, type GrowthSearch } from '@/features/money/exports';
import { loadGrowth, validateGrowthSearch } from '@/features/money/routing';
import { pageSearch } from '@/lib';

/* Strategy, with Growth's numbers on one board: the strategy as written (`?v=` a past version) first among Growth's
   sections. `?segment=` picks the scope, `?month=` the month, `?panel=` opens a channel or a KPI beside. Company and
   Money meet only here: Money imports Company, so Company hands its parts over as slots and never imports Money. */
export const Route = createFileRoute('/company/strategy')({
  // The router lays what this returns over the address's own values, so a word it refuses is cleared by name: a
  // `?segment=42` or `?v=true` the address parsed as JSON never reaches the page.
  validateSearch: (s: Record<string, unknown>): GrowthSearch & { v?: number } => ({
    segment: undefined,
    month: undefined,
    panel: undefined,
    ...validateGrowthSearch(s),
    v: strategySearch(s).v,
  }),
  // Only what the first reads use: a version, an open panel or a chat does not read again.
  loaderDeps: ({ search: { segment, month } }) => ({ segment, month }),
  // Both reads start here and neither is awaited: each half of the board draws its own loading and failure, so a slow
  // or failed one never holds back the other.
  loader: ({ context: { queryClient }, deps }) => {
    void loadStrategy(queryClient, 'strategy').catch(() => undefined);
    void loadGrowth(queryClient, deps).catch(() => undefined);
  },
  component: Strategy,
});

function Strategy() {
  const search = Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true });
  // a past version asked for is the strategy's to read, or to say why it could not
  const noStrategy = useNoStrategy() && !search.v;
  return <GrowthPage search={search} head={strategyHead('strategy')} lead={<StrategyRead v={search.v} />} leadEmpty={noStrategy} />;
}
