import { createFileRoute, redirect } from '@tanstack/react-router';
import { PermissionsPage } from '@/features/permissions/exports';
import { loadPermissions, permissionsSearch } from '@/features/permissions/routing';
import { pageSearch } from '@/lib';

/** Access & Budgets: who can see, read, write and manage (`?tab=access`), caps and budgets (`?tab=caps`), and access
    requests with their log (`?tab=requests`). The old Rules & defaults view (`?tab=rules`) moved to Rules. */
export const Route = createFileRoute('/permissions')({
  validateSearch: permissionsSearch,
  beforeLoad: ({ search }) => {
    if (search.tab === 'rules') throw redirect({ to: '/rules', search: { panel: 'defaults' }, replace: true });
  },
  loaderDeps: ({ search }) => ({ tab: search.tab, kind: search.kind, id: search.id, scope: search.scope }),
  // started, never waited for: the page stands with its switch while a view or a scope is read
  loader: ({ context: { queryClient }, deps }) => void loadPermissions(queryClient, deps),
  component: PermissionsRoute,
});

function PermissionsRoute() {
  return <PermissionsPage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
