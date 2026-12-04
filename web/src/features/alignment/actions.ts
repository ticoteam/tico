import type { AnyRouter } from '@tanstack/react-router';
import * as z from 'zod/mini';
import { defineAction } from '@/actions';

/* Alignment's own moves: its filters and its Proposals panel. They live in the address, so Back undoes them; the goal
   and update changes are the goals.* and updates.* actions. */

const here = (router: AnyRouter, patch: Record<string, unknown>, replace = false) =>
  router.navigate({ to: '/alignment', search: (prev: Record<string, unknown>) => ({ ...(router.state.location.pathname === '/alignment' ? prev : {}), ...patch }) as never, replace });

export const filterAlignment = defineAction({
  id: 'alignment.filter',
  title: 'Filter Alignment: My team or All, only yellow and red goals, or words to find',
  kind: 'view',
  input: z.strictObject({
    scope: z.optional(z.enum(['team', 'all'] as const)),
    risk: z.optional(z.boolean()),
    q: z.optional(z.string().check(z.maxLength(120))),
  }),
  run: ({ router }, { scope, risk, q }) =>
    here(
      router,
      {
        // A goal the address names outside My team shows All: back to My team lets that goal go, or All would return.
        ...(scope !== undefined && { scope: scope === 'all' ? 'all' : undefined, ...(scope === 'team' && { goal: undefined }) }),
        ...(risk !== undefined && { status: risk ? 'at_risk' : undefined }),
        ...(q !== undefined && { q: q.trim() || undefined }),
      },
      true,
    ),
  did: ({ scope, risk, q }) => (q ? `Found “${q}”` : risk ? 'Showing yellow and red goals' : scope === 'all' ? 'Showing everyone' : 'Showing your team'),
});

export const openProposals = defineAction({
  id: 'alignment.openProposals',
  title: 'Open the goal proposals that wait on you',
  kind: 'view',
  input: z.strictObject({}),
  run: ({ router }) => here(router, { panel: 'proposals', open: undefined }),
  show: ({ router }) => here(router, { panel: 'proposals', open: undefined }),
  did: () => 'Opened the proposals',
  target: () => ({ kind: 'panel', id: 'proposals' }),
});

export const closePanel = defineAction({
  id: 'alignment.closePanel',
  title: 'Close the proposals beside Alignment',
  kind: 'view',
  input: z.strictObject({}),
  run: ({ router }) => here(router, { panel: undefined }),
  did: () => 'Closed the proposals',
});
