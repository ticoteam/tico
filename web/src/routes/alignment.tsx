import { createFileRoute } from '@tanstack/react-router';
import { AlignmentPage } from '@/features/alignment/exports';
import { alignmentSearch, loadAlignment } from '@/features/alignment/routing';
import { pageSearch } from '@/lib';

/** Alignment: the org chart with each teammate's goals and newest update. `?open=` opens an update beside it. */
export const Route = createFileRoute('/alignment')({
  validateSearch: alignmentSearch,
  loader: ({ context: { queryClient } }) => loadAlignment(queryClient),
  component: AlignmentRoute,
});

function AlignmentRoute() {
  return <AlignmentPage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
