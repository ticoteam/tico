import { createFileRoute, redirect } from '@tanstack/react-router';

/* Threads' old list: the Inbox's Threads lane, where every thread is (its All threads). */
export const Route = createFileRoute('/threads/')({
  beforeLoad: ({ search }) => {
    throw redirect({ to: '/inbox', search: { ...(search as Record<string, unknown>), lane: 'threads' } as never, replace: true });
  },
  component: () => null,
});
