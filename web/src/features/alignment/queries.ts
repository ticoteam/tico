import { queryOptions } from '@tanstack/react-query';
import { operation } from '@/api/client';
import type { Page } from '@/api/schema';

export const COMPANY_PLAN_TARGET = 'company:company';

export interface PlanRef {
  id: string;
  title: string;
  updated_at: string;
}

const MAX_PLAN_PAGES = 4;

/** Active plan pages readable by this viewer, indexed by link target (`company:company`, `bot:<id>`, `human:<id>`). */
export const allPlansQuery = queryOptions({
  queryKey: ['pages', 'plans', 'all'] as const,
  queryFn: async ({ signal }) => {
    const byTarget = new Map<string, PlanRef>();
    let cursor = '';
    for (let i = 0; i < MAX_PLAN_PAGES; i++) {
      const res = await operation('GET /api/v2/pages', { query: { role: 'plan', limit: 50, ...(cursor ? { cursor } : {}) } }, { signal });
      for (const page of res.pages ?? []) {
        const ref: PlanRef = { id: page.file_id, title: page.title || 'Plan', updated_at: page.updated_at };
        for (const link of page.links ?? []) {
          if (link.role === 'plan' && !link.target.startsWith('task:')) {
            byTarget.set(link.target, ref);
          }
        }
      }
      if (!res.has_more || !res.next_cursor) break;
      cursor = res.next_cursor;
    }
    return byTarget;
  },
});

/** One node's active plan page, if readable by this viewer. */
export const nodePlanQuery = (target: string) =>
  queryOptions({
    queryKey: ['pages', 'plans', target] as const,
    queryFn: async ({ signal }): Promise<PlanRef | null> => {
      const res = await operation('GET /api/v2/pages', { query: { linked: target, role: 'plan', limit: 1 } }, { signal });
      const first: Page | undefined = res.pages?.[0];
      return first ? { id: first.file_id, title: first.title || 'Plan', updated_at: first.updated_at } : null;
    },
  });

export const pickablePagesQuery = queryOptions({
  queryKey: ['pages', 'plans', 'pickable'] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/pages', { query: { limit: 50 } }, { signal }),
});
