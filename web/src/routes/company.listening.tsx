import { createFileRoute, redirect } from '@tanstack/react-router';
import { validateListeningSearch } from '@/features/routines/routing';

/** Listening's old address: its watches are on Market now. A watch, its sources, a match and a search come along, so
    links in notifications and runs still open the same match. */
export const Route = createFileRoute('/company/listening')({
  beforeLoad: ({ search }) => {
    throw redirect({ to: '/company/market', search: validateListeningSearch(search as Record<string, unknown>), replace: true });
  },
  component: () => null,
});
