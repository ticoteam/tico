import { createFileRoute, redirect } from '@tanstack/react-router';
import { fromGoals } from '@/features/alignment/routing';

/* Strategy's old tabs: Strategy and Brand are gone. Each passes on with the shell's words (a thread's chat beside it,
   an open task): Goals to Alignment, with the goal it had open; Market (gone) to Listening; Brand, Org and any other
   to Alignment. */
export const Route = createFileRoute('/company/strategy_/$tab')({
  beforeLoad: ({ params, search }) => {
    // Strategy's own words stay behind; the shell's come along.
    const { panel, v: _v, edit: _e, ...shell } = search as Record<string, unknown>;
    if (params.tab === 'goals') {
      const to = fromGoals(typeof panel === 'string' ? panel : undefined);
      throw redirect({ to: to.to, search: { ...shell, ...to.search } as never, replace: true });
    }
    if (params.tab === 'market') throw redirect({ to: '/company/listening', search: shell as never, replace: true });
    throw redirect({ to: '/alignment', search: shell as never, replace: true });
  },
  component: () => null,
});
