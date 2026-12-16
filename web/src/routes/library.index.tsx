import { createFileRoute, redirect } from '@tanstack/react-router';

// Library has no page of its own: it opens on Apps.
export const Route = createFileRoute('/library/')({
  beforeLoad: () => {
    throw redirect({ to: '/library/tools', replace: true });
  },
  component: () => null,
});
