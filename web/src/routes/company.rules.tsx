import { createFileRoute, redirect } from '@tanstack/react-router';
import { validateRulesSearch } from '@/features/routines/routing';

/** Legacy `/company/rules` redirect → top-level `/rules` (or `/company/routines` for legacy due/on-tasks tabs). */
export const Route = createFileRoute('/company/rules')({
  validateSearch: validateRulesSearch,
  beforeLoad: ({ search }) => {
    if (search.tab === 'due' || search.tab === 'on-tasks') {
      throw redirect({
        to: '/company/routines',
        search: {
          ...(search.panel ? { panel: search.panel } : {}),
          ...(search.q ? { q: search.q } : {}),
        },
        replace: true,
      });
    }
    throw redirect({ to: '/rules', search, replace: true });
  },
});
