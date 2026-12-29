import { createFileRoute, redirect } from '@tanstack/react-router';
import { validateListeningSearch } from '@/features/routines/routing';

/** Market's old address: Market is gone and its watches are Listening's again. A watch, its sources, a match and a
    search come along, so links in notifications and runs still open the same match; so do the shell's own words (a
    thread's chat beside it, `via=thread`, an open task). */
export const Route = createFileRoute('/company/market')({
  beforeLoad: ({ search }) => {
    const { watch: _w, tab: _t, match: _m, q: _q, panel: _p, ...shell } = search as Record<string, unknown>;
    throw redirect({ to: '/company/listening', search: { ...shell, ...validateListeningSearch(search as Record<string, unknown>) } as never, replace: true });
  },
  component: () => null,
});
