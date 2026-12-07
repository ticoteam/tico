import { createFileRoute, redirect } from '@tanstack/react-router';

/* An old Flow link: the Inbox, where what waits on the person is. The shell's own words (an open chat) come along. */
export const Route = createFileRoute('/flow/')({
  beforeLoad: ({ search }) => {
    const { view: _view, ...shell } = search as Record<string, unknown>;
    throw redirect({ to: '/inbox', search: shell as never, replace: true });
  },
  component: () => null,
});
