import { createFileRoute, redirect } from '@tanstack/react-router';
import { fromUpdates } from '@/features/alignment/routing';

/* The old Daily, Weekly and Archive tabs: each lands on Alignment, with the update it named open. */
export const Route = createFileRoute('/updates/$tab')({
  beforeLoad: ({ search }) => {
    throw redirect({ to: '/alignment', search: fromUpdates(search as Record<string, unknown>), replace: true });
  },
});
