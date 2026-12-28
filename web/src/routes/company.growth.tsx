import { createFileRoute, redirect } from '@tanstack/react-router';

/** Growth's old address opens Alignment (Goals & Plans). Its own words (segment, month, panel) stay behind; the
    shell's come along (a thread's chat beside it, `via=thread`, an open task). */
export const Route = createFileRoute('/company/growth')({
  beforeLoad: ({ search }) => {
    const { segment: _s, month: _m, panel: _p, ...shell } = search as Record<string, unknown>;
    throw redirect({ to: '/alignment', search: shell as never, replace: true });
  },
  component: () => null,
});
