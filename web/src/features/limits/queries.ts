import { queryOptions, type QueryClient } from '@tanstack/react-query';
import { api, operation } from '@/api/client';
import type { ApiOperations } from '@/api/schema';
import { queryClient } from '@/data';

export type LimitsCatalog = ApiOperations['GET /api/v2/limits']['response'];
export type LimitPatchBody = ApiOperations['PATCH /api/v2/limits']['body'];
export type LimitActiveItem = LimitsCatalog['active'][number];
export type LimitMoneyRow = LimitsCatalog['money']['rows'][number];
export type LimitPaceRow = LimitsCatalog['pace']['rows'][number];
export type LimitOrigin = LimitMoneyRow['origin'];

export interface LimitsSearch {
  scope?: string;
  action?: string;
  period?: string;
  edit?: string;
}

export const LIMITS_ROOT = ['limits'] as const;

export const limitsCatalogQuery = (scope?: string) =>
  queryOptions({
    queryKey: [...LIMITS_ROOT, scope ?? 'company'] as const,
    queryFn: ({ signal }) =>
      operation('GET /api/v2/limits', { query: scope ? { scope } : {} }, { signal }),
  });

export function loadLimits(qc: QueryClient, scope?: string) {
  return qc.ensureQueryData(limitsCatalogQuery(scope));
}

export function invalidateLimits() {
  void queryClient.invalidateQueries({ queryKey: LIMITS_ROOT });
  void queryClient.invalidateQueries({ queryKey: ['usage', 'limits'] });
}

export async function saveLimit(body: LimitPatchBody): Promise<LimitsCatalog> {
  const next = await operation('PATCH /api/v2/limits', { body });
  queryClient.setQueryData([...LIMITS_ROOT, body.scope ?? 'company'], next);
  invalidateLimits();
  return next;
}

export async function releaseRunaway(bot: string, scope?: string, holdId?: string | null) {
  const res = await operation('POST /api/v2/limits/release', {
    body: { bot, ...(scope ? { scope } : {}), ...(holdId ? { hold_id: holdId } : {}) },
  });
  queryClient.setQueryData([...LIMITS_ROOT, scope ?? 'company'], res.catalog);
  invalidateLimits();
  return res;
}

export async function resumeCompanyPause() {
  await api.post('/api/v2/company/resume', {});
  invalidateLimits();
}
