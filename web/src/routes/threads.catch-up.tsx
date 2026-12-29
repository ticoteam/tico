import { createFileRoute, redirect } from '@tanstack/react-router';

/* Catch up is the Inbox's Threads now: an old link lands on the Inbox. */
export const Route = createFileRoute('/threads/catch-up')({
  beforeLoad: () => {
    throw redirect({ to: '/inbox', replace: true });
  },
});
