import { createFileRoute, redirect } from '@tanstack/react-router';

// Library has no page of its own: it opens on Files.
export const Route = createFileRoute('/library/')({
  beforeLoad: () => {
    throw redirect({ to: '/library/files', replace: true });
  },
  component: () => null,
});
