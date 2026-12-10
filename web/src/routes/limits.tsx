import { createFileRoute, redirect } from '@tanstack/react-router';
import type { LimitsSearch } from '@/features/limits/routing';
import { capsSearch } from '@/features/permissions/routing';

/** Limits lives in Access & Limits › Caps & Budgets: an old `/limits` link lands there with its scope, period and
    editor kept. */
export const Route = createFileRoute('/limits')({
  validateSearch: (raw: Record<string, unknown>): LimitsSearch => ({
    ...(typeof raw.scope === 'string' && raw.scope ? { scope: raw.scope } : {}),
    ...(typeof raw.action === 'string' && raw.action ? { action: raw.action } : {}),
    ...(typeof raw.period === 'string' && raw.period ? { period: raw.period } : {}),
    ...(typeof raw.edit === 'string' && raw.edit ? { edit: raw.edit } : {}),
  }),
  beforeLoad: ({ search }) => {
    throw redirect({ to: '/permissions', search: capsSearch(search), replace: true });
  },
});
