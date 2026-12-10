import { createFileRoute } from '@tanstack/react-router';
import { StrategyPage } from '@/features/company/exports';
import { loadStrategy, strategySearch } from '@/features/company/routing';

/* Strategy: the strategy as written, `?v=` a past version. Brand is the other tab, /company/strategy/brand. */
export const Route = createFileRoute('/company/strategy')({
  // The router lays what this returns over the address's own values, so a `?v=true` the address parsed as JSON is
  // cleared by name and never reaches the page.
  validateSearch: (s: Record<string, unknown>): { v?: number } => ({ v: strategySearch(s).v }),
  // Not awaited: the page draws its own loading and failure.
  loader: ({ context: { queryClient } }) => {
    void loadStrategy(queryClient, 'strategy').catch(() => undefined);
  },
  component: Strategy,
});

function Strategy() {
  return <StrategyPage v={Route.useSearch({ select: (s) => s.v })} />;
}
