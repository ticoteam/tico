import { createFileRoute, redirect } from '@tanstack/react-router';

/** Strategy's old address: Strategy is gone, and the vision and goals live on Alignment (Goals & Plans). Its own
    words (panel, version) stay behind; the shell's come along (a thread's chat beside it, `via=thread`, an open task). */
export const Route = createFileRoute('/company/strategy')({
  beforeLoad: ({ search }) => {
    const { panel: _p, v: _v, edit: _e, ...shell } = search as Record<string, unknown>;
    throw redirect({ to: '/alignment', search: shell as never, replace: true });
  },
  component: () => null,
});
