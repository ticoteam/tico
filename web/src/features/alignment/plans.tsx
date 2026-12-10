import { queryOptions, useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { operation } from '@/api/client';
import type { Page } from '@/api/schema';
import { queryClient } from '@/data';
import { Ago } from '@/kit/Ago';
import { Link } from '@/kit/Link';
import { Menu, MenuItem } from '@/kit/Menu';
import { toast } from '@/kit/Toast';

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

const pickablePagesQuery = queryOptions({
  queryKey: ['pages', 'plans', 'pickable'] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/pages', { query: { limit: 50 } }, { signal }),
});

async function attachPlan(pageId: string, target: string) {
  try {
    await operation('POST /api/v2/pages/{fid}/links', { path: { fid: pageId }, body: { target, role: 'plan' } });
    await queryClient.invalidateQueries({ queryKey: ['pages', 'plans'] });
  } catch (err) {
    toast({ text: err instanceof Error ? err.message : 'Could not link plan', kind: 'failed' });
  }
}

export function planHref(pageId: string): string {
  return `/library/pages?${new URLSearchParams({ file: pageId }).toString()}`;
}

export function PlanChip({
  target,
  plan,
  maySet = false,
  label = 'Plan',
  className = 'al-plan',
}: {
  target: string;
  plan: PlanRef | null | undefined;
  maySet?: boolean;
  label?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const pages = useQuery({ ...pickablePagesQuery, enabled: open && maySet && !plan });
  if (plan) {
    return (
      <Link href={planHref(plan.id)} className={className} title={plan.title} data-target={`plan:${target}`}>
        <span className="al-plan-t">{plan.title || label}</span>
        {plan.updated_at && <Ago at={plan.updated_at} className="row-age" />}
      </Link>
    );
  }
  if (!maySet) return null;
  const list = (pages.data?.pages ?? []).filter((p) => p.may_write !== false);
  return (
    <Menu
      open={open}
      onOpenChange={setOpen}
      trigger={
        <button type="button" className="al-add-btn al-plan-add" data-target={`plan-add:${target}`}>
          + {label}
        </button>
      }
    >
      {list.map((p) => (
        <MenuItem key={p.file_id} label={p.title || 'Untitled page'} onSelect={() => void attachPlan(p.file_id, target)} />
      ))}
      {!list.length && (
        <MenuItem
          label={pages.isSuccess ? 'No pages yet' : pages.isError ? "Couldn't load pages" : 'Loading'}
          disabled
          onSelect={() => {}}
        />
      )}
    </Menu>
  );
}
