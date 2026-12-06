import { createFileRoute } from '@tanstack/react-router';
import { ImprovePage, improveSearch, loadImprove } from '@/features/improve/exports';
import { pageSearch } from '@/lib';

/** Improve: the org chart with the changes proposed for each part. `?node=` opens a node's inspector, `?queue=1` the
    changes waiting. */
export const Route = createFileRoute('/improve')({
  validateSearch: improveSearch,
  loader: ({ context: { queryClient } }) => loadImprove(queryClient),
  component: ImproveRoute,
});

function ImproveRoute() {
  return <ImprovePage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
