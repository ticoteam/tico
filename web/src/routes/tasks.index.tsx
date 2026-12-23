import { createFileRoute, redirect } from '@tanstack/react-router';
import { TasksPending } from '@/features/tasks/exports';
import { ALL_TASKS, pipelinesQuery, tasksHome } from '@/features/tasks/routing';

/* Tasks opens a list: the one opened last (a pipeline, or All tasks), else General, else the first pipeline. An old
   For you or Snoozed link opens the Inbox, where what waits on the person is now; an old This thread link, the list.
   The shell's own words (an open chat) come along. */
export const Route = createFileRoute('/tasks/')({
  beforeLoad: async ({ context: { queryClient }, search, location }) => {
    const { pill, ...shell } = search as Record<string, unknown>;
    if (pill === 'for-you') throw redirect({ to: '/inbox', search: shell as never, replace: true });
    if (pill === 'snoozed') throw redirect({ to: '/inbox', search: { ...shell, section: 'snoozed' } as never, replace: true });
    const home = tasksHome(await queryClient.ensureQueryData(pipelinesQuery));
    const state = location.state.phoneBoard ? { phoneBoard: true } : undefined;
    if (home === ALL_TASKS) throw redirect({ to: '/tasks/all', state, search: shell as never, replace: true });
    throw redirect({ to: '/tasks/$pipeline', params: { pipeline: home }, state, search: shell as never, replace: true });
  },
  pendingComponent: TasksPending,
  component: () => null,
});
