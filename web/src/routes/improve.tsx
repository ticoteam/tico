import { createFileRoute } from '@tanstack/react-router';
import { ImprovePage, improveSearch, loadImprove } from '@/features/improve/exports';
import { pageSearch } from '@/lib';

/** Suggestions: the queue of changes proposed for the company, and the org chart with them on each part. `?show=`
    filters the queue (applied, all), `?view=chart` opens the chart, and `?node=` a node's inspector on it. */
export const Route = createFileRoute('/improve')({
  validateSearch: improveSearch,
  loader: ({ context: { queryClient } }) => loadImprove(queryClient),
  component: ImproveRoute,
});

function ImproveRoute() {
  return <ImprovePage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
