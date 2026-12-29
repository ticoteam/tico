import { createFileRoute } from '@tanstack/react-router';
import { openCold } from '@/features/task/routing';
import { TasksPending } from '@/features/tasks/exports';

/* `/tasks/<pipeline>/<n>/<tab>`: the task over its board, on that tab (Details' file, a version, an ask kept). */
export const Route = createFileRoute('/tasks/$pipeline/$task/$tab')({
  beforeLoad: openCold,
  pendingComponent: TasksPending,
  component: () => null,
});
