import { createFileRoute } from '@tanstack/react-router';
import { PermissionsPage } from '@/features/permissions/exports';
import { loadPermissions, permissionsSearch } from '@/features/permissions/routing';
import { pageSearch } from '@/lib';

/** Permissions: who can see, read, write, and manage teammates, resources, rules, and requests. */
export const Route = createFileRoute('/permissions')({
  validateSearch: permissionsSearch,
  loaderDeps: ({ search }) => ({ tab: search.tab, kind: search.kind, id: search.id }),
  loader: ({ context: { queryClient }, deps }) => loadPermissions(queryClient, deps),
  component: PermissionsRoute,
});

function PermissionsRoute() {
  return <PermissionsPage search={Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true })} />;
}
