import { createFileRoute } from '@tanstack/react-router';
import { openCold } from '@/features/task/routing';
import { TasksPending } from '@/features/tasks/exports';

/* `/task/<n>` (its tab as `?tab=`): the task over Tasks, with Needs you beside it. */
export const Route = createFileRoute('/task/$task')({
  beforeLoad: openCold,
  pendingComponent: TasksPending,
  component: () => null,
});
