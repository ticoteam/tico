import { createFileRoute } from '@tanstack/react-router';
import { FleetPage } from '@/features/fleet/exports';
import { validateFleetSearch } from '@/features/fleet/routing';

export const Route = createFileRoute('/fleet')({
  validateSearch: validateFleetSearch,
  component: FleetRoute,
});

function FleetRoute() {
  const search = Route.useSearch({ select: (s) => validateFleetSearch(s as Record<string, unknown>), structuralSharing: true });
  return <FleetPage search={search} />;
}
