import { createFileRoute, redirect } from '@tanstack/react-router';
import { validateGrowthSearch } from '@/features/money/routing';

/** Growth's old address: its numbers are on Strategy now. A segment, a month and an open channel or KPI come along, so
    links from Alignment, notifications and runs still open the same panel; so do the shell's own words (a thread's chat
    beside it, `via=thread`, an open task). */
export const Route = createFileRoute('/company/growth')({
  beforeLoad: ({ search }) => {
    const { segment: _s, month: _m, panel: _p, ...shell } = search as Record<string, unknown>;
    throw redirect({ to: '/company/strategy', search: { ...shell, ...validateGrowthSearch(search as Record<string, unknown>) } as never, replace: true });
  },
  component: () => null,
});
