import { createFileRoute, redirect } from '@tanstack/react-router';
import { docsSearch, type FilesSearch } from '@/features/library/routing';

// Docs and External sources are now part of Library › Files; keep a 1-hop redirect so bookmarks and links never break.
// The shell's own words (a chat beside it, `via=thread`, a task open over it) come along.
export const Route = createFileRoute('/library/docs')({
  validateSearch: docsSearch,
  beforeLoad: ({ search }) => {
    const { q: _q, tab: _tab, panel: _p, archived: _a, ...shell } = search as Record<string, unknown>;
    const next: FilesSearch = {
      ...shell,
      kind: search.tab === 'sources' ? 'external' : 'doc',
    };
    if (search.q) next.q = search.q;
    if (search.archived) next.archived = 1;
    if (search.panel) next.panel = search.panel;
    throw redirect({ to: '/library/files', search: next, replace: true });
  },
  component: () => null,
});
