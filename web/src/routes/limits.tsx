import { createFileRoute } from '@tanstack/react-router';
import { LimitsPage, loadLimits, type LimitsSearch } from '@/features/limits/exports';
import { pageSearch } from '@/lib';

export const Route = createFileRoute('/limits')({
  validateSearch: (raw: Record<string, unknown>): LimitsSearch => ({
    ...(typeof raw.scope === 'string' && raw.scope ? { scope: raw.scope } : {}),
    ...(typeof raw.action === 'string' && raw.action ? { action: raw.action } : {}),
    ...(typeof raw.period === 'string' && raw.period ? { period: raw.period } : {}),
    ...(typeof raw.edit === 'string' && raw.edit ? { edit: raw.edit } : {}),
  }),
  loaderDeps: ({ search }) => ({ scope: search.scope }),
  loader: ({ deps, context: { queryClient } }) => loadLimits(queryClient, deps.scope),
  component: LimitsRoute,
});

function LimitsRoute() {
  return <LimitsPage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
