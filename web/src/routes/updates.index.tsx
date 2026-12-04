import { createFileRoute, redirect } from '@tanstack/react-router';
import { fromUpdates } from '@/features/alignment/routing';

/* Updates is part of Alignment now: an old link lands there, with the update it named open beside its author. */
export const Route = createFileRoute('/updates/')({
  beforeLoad: ({ search }) => {
    throw redirect({ to: '/alignment', search: fromUpdates(search as Record<string, unknown>), replace: true });
  },
});
