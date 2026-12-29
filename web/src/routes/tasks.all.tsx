import { createFileRoute } from '@tanstack/react-router';
import { AllTasksPage, TasksPending } from '@/features/tasks/exports';
import { pageSearch } from '@/lib';
import { allTasksQuery, filtersOf, needsReady, pipelinesQuery, validateTasksSearch } from '@/features/tasks/routing';

/** All tasks: every open task, grouped by pipeline; its filters live in the address as a pipeline's do. */
export const Route = createFileRoute('/tasks/all')({
  validateSearch: validateTasksSearch,
  loaderDeps: ({ search }) => filtersOf(search),
  loader: ({ context: { queryClient: qc }, deps }) =>
    Promise.all([qc.ensureQueryData(pipelinesQuery), qc.ensureQueryData(allTasksQuery(deps)), needsReady(qc)]),
  pendingComponent: TasksPending,
  component: Page,
});

function Page() {
  const search = Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true });
  return <AllTasksPage search={search} />;
}
