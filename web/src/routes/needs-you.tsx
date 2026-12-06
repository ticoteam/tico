import { createFileRoute, redirect } from '@tanstack/react-router';

/** Needs you's old address: what needs you is the Inbox's Tasks now, so an old link, whatever view it names (All,
    Snoozed, Done or Mine), opens the Inbox, the shell's own words (an open chat) kept. */
export const Route = createFileRoute('/needs-you')({
  beforeLoad: ({ search }) => {
    const { view: _view, ...shell } = search as Record<string, unknown>;
    throw redirect({ to: '/inbox', search: shell as never, replace: true });
  },
  component: () => null,
});
