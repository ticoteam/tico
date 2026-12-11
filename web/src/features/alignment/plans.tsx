import { queryOptions, useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { refusal, run } from '@/actions';
import { operation } from '@/api/client';
import type { Page } from '@/api/schema';
import { queryClient } from '@/data';
import { FileLink } from '@/conversation/FileLink';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { Popover } from '@/kit/Popover';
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

/** What Tico is asked to do for `+ Plan`'s New plan: write the page and link it to this node, as `attachPlan` would. */
function planAsk(target: string, ownerName: string | undefined): string {
  const goals = ownerName ? `${ownerName}'s goals` : 'these goals';
  return `Draft a concise plan page for ${goals} on Alignment, as an HTML page in the Library, then link it as the plan for ${target} (role "plan").`;
}

/** Pages listed while the search box is empty; a search shows every page that matches. */
const FIRST_PAGES = 8;

export function PlanChip({
  target,
  plan,
  maySet = false,
  label = 'Plan',
  className = 'al-plan',
  ownerName,
  compact = false,
}: {
  target: string;
  plan: PlanRef | null | undefined;
  maySet?: boolean;
  label?: string;
  className?: string;
  /** Whose plan it is, in Tico's words: "the company", or the teammate's name. */
  ownerName?: string;
  /** A chart row: a set plan is a page icon and its date, with its title in a peek; none is a quiet `+`. */
  compact?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [words, setWords] = useState('');
  const pages = useQuery({ ...pickablePagesQuery, enabled: open && maySet && !plan });
  if (plan && compact) {
    return (
      <FileLink file={plan.id} className={`${className} is-compact`} title={plan.title} aria-label={`Plan: ${plan.title || label}`} data-target={`plan:${target}`}>
        <Icon name="file" />
        {plan.updated_at && <Ago at={plan.updated_at} className="row-age" />}
        <span className="al-peek" aria-hidden>
          <b className="al-peek-t">{plan.title || label}</b>
          <span className="al-peek-k">
            Plan{plan.updated_at && ' · Updated '}
            {plan.updated_at && <Ago at={plan.updated_at} />}
          </span>
        </span>
      </FileLink>
    );
  }
  if (plan) {
    return (
      <FileLink file={plan.id} className={className} title={plan.title} data-target={`plan:${target}`}>
        <span className="al-plan-t">{plan.title || label}</span>
        {plan.updated_at && <Ago at={plan.updated_at} className="row-age" />}
      </FileLink>
    );
  }
  if (!maySet) return null;
  const toggle = (next: boolean) => {
    setOpen(next);
    if (!next) setWords('');
  };
  const writable = (pages.data?.pages ?? []).filter((p) => p.may_write !== false);
  const needle = words.trim().toLowerCase();
  const list = needle ? writable.filter((p) => (p.title || 'Untitled page').toLowerCase().includes(needle)) : writable.slice(0, FIRST_PAGES);
  const draft = async () => {
    toggle(false);
    const r = await run('tico.ask', { text: planAsk(target, ownerName) }, { via: 'click' });
    if (!r.ok) toast(refusal(r, "Couldn't ask Tico"));
  };
  return (
    <Popover
      open={open}
      onOpenChange={toggle}
      className="al-plan-pop"
      label={`Add a ${label.toLowerCase()}`}
      trigger={
        compact ? (
          <button type="button" className="al-add-quiet" data-target={`plan-add:${target}`} aria-label={`Add plan for ${ownerName ?? 'this teammate'}`} title="Add plan">
            <Icon name="plus" />
          </button>
        ) : (
          <button type="button" className="al-add-btn al-plan-add" data-target={`plan-add:${target}`}>
            + {label}
          </button>
        )
      }
    >
      <Button variant="primary" icon="plus" className="al-plan-new" onClick={() => void draft()}>
        New plan
      </Button>
      <div className="al-plan-or">Or attach an existing page</div>
      <input
        type="search"
        className="al-plan-find"
        placeholder="Search pages…"
        aria-label="Search pages"
        value={words}
        onChange={(e) => setWords(e.target.value)}
      />
      <ul className="al-plan-list" aria-label="Pages">
        {list.map((p) => (
          <li key={p.file_id}>
            <button
              type="button"
              className="al-plan-pick"
              onClick={() => {
                toggle(false);
                void attachPlan(p.file_id, target);
              }}
            >
              <span className="al-plan-t">{p.title || 'Untitled page'}</span>
              {p.updated_at && <Ago at={p.updated_at} className="row-age" />}
            </button>
          </li>
        ))}
      </ul>
      {!list.length && (
        <p className="al-plan-empty">
          {pages.isError ? "Couldn't load pages" : !pages.isSuccess ? 'Loading' : needle ? 'No pages match' : 'No pages yet'}
        </p>
      )}
    </Popover>
  );
}
