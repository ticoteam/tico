import { queryOptions } from '@tanstack/react-query';
import { operation } from '@/api/client';
import type { ModuleView, Readiness } from '@/api/schema';
import { queryClient } from '@/data';

/* Settings > Modules' reads and writes (backend/module_state.py, backend/modules/finance/turn_off_routes.py). A
   module's view carries its phase and what still stops it turning off; the turn-off sheet reads the same list again
   while it is open, so a blocker resolved elsewhere leaves it. */

export type { ModuleView, Readiness };

const modulesKey = ['modules'] as const;

/** Every optional module, with its state, phase and readiness (GET /api/v2/modules). Owners and admins. */
export const modulesQuery = queryOptions({
  queryKey: modulesKey,
  queryFn: async ({ signal }) => (await operation('GET /api/v2/modules', {}, { signal })).modules,
});

const settle = (view: ModuleView) => {
  queryClient.setQueryData(modulesKey, (list: ModuleView[] | undefined) => list?.map((m) => (m.id === view.id ? view : m)));
  void queryClient.invalidateQueries({ queryKey: modulesKey });
};

/** Move a module on or into turning off, or confirm (or take back) its turn-off at the next restart. */
export async function setModule(id: string, body: { state?: 'on' | 'turning_off'; off_at_restart?: boolean }): Promise<ModuleView> {
  const view = await operation('POST /api/v2/modules/{module_id}', { path: { module_id: id }, body });
  settle(view);
  return view;
}

/** What one card's freeze came to: `committed` froze it; anything else (denied, failed, waiting on an OK) did not. */
export interface FreezeOutcome {
  status: string;
  reason: string;
}

/** While Finance turns off: freeze every active card no one kept active. What each card's freeze came to, by card. */
export async function freezeCards(): Promise<Record<string, FreezeOutcome>> {
  const answer = (await operation('POST /api/v2/finance/turn-off/freeze-cards', { body: {} })) as { cards?: Record<string, FreezeOutcome> };
  await queryClient.invalidateQueries({ queryKey: modulesKey });
  return answer.cards ?? {};
}

/** While Finance turns off: keep one card active, or the current Agent Tools key stopped; `keep: false` takes it back. */
export async function acknowledge(body: { what: 'card' | 'gateway_key'; card_id?: string; keep: boolean }): Promise<void> {
  await operation('POST /api/v2/finance/turn-off/acknowledge', { body });
  await queryClient.invalidateQueries({ queryKey: modulesKey });
}
