import { createFileRoute } from '@tanstack/react-router';
import { FleetPage } from '@/features/fleet/exports';
import { loadHome, validateFleetSearch } from '@/features/fleet/routing';

export const Route = createFileRoute('/fleet')({
  validateSearch: validateFleetSearch,
  loader: ({ context: { queryClient } }) => loadHome(queryClient),
  component: FleetRoute,
});

function FleetRoute() {
  const search = Route.useSearch({ select: (s) => validateFleetSearch(s as Record<string, unknown>), structuralSharing: true });
  return <FleetPage search={search} />;
}
