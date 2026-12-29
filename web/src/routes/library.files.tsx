import { createFileRoute } from '@tanstack/react-router';
import { FilesPage } from '@/features/library/exports';
import { filesSearch, loadFiles } from '@/features/library/routing';
import { pageSearch } from '@/lib';

export const Route = createFileRoute('/library/files')({
  validateSearch: filesSearch,
  loaderDeps: ({ search }) => ({
    kind: search.kind,
    file: search.file,
    q: search.file ? undefined : search.q,
    tag: search.file ? undefined : search.tag,
    ...(search.file
      ? {}
      : {
          ...(search.linked ? { linked: search.linked } : {}),
          ...(search.writer ? { writer: search.writer } : {}),
          ...(search.stale ? { stale: search.stale } : {}),
          ...(search.archived ? { archived: search.archived } : {}),
        }),
  }),
  loader: ({ deps, context: { queryClient } }) => loadFiles(queryClient, deps),
  component: Files,
});

function Files() {
  return <FilesPage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
