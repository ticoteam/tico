import { createFileRoute, redirect } from '@tanstack/react-router';
import { RulesPage } from '@/features/routines/exports';
import { loadRules, validateRulesSearch } from '@/features/routines/routing';
import { pageSearch } from '@/lib';

/** Rules: flat zero-tab table (`?scope=`, `?action=`, `?q=`, `?panel=`), normalizing legacy `?tab=` bookmarks. */
export const Route = createFileRoute('/company/rules')({
  validateSearch: validateRulesSearch,
  beforeLoad: ({ search }) => {
    // Legacy ?tab=due and ?tab=on-tasks move to Routines while preserving ?panel= and ?q=.
    if (search.tab === 'due' || search.tab === 'on-tasks') {
      throw redirect({
        to: '/company/routines',
        search: {
          ...(search.panel ? { panel: search.panel } : {}),
          ...(search.q ? { q: search.q } : {}),
        },
        replace: true,
      });
    }
  },
  loaderDeps: ({ search: { scope, action, q, who, suggested } }) => ({ scope, action, q, who, suggested }),
  loader: ({ context, deps }) => loadRules(context.queryClient, deps),
  component: Page,
});

function Page() {
  return <RulesPage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
