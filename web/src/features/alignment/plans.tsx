import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { refusal, run } from '@/actions';
import { operation } from '@/api/client';
import { queryClient } from '@/data';
import { FileLink } from '@/conversation/FileLink';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { Popover } from '@/kit/Popover';
import { toast } from '@/kit/Toast';
import { allPlansQuery, COMPANY_PLAN_TARGET, nodePlanQuery, pickablePagesQuery, type PlanRef } from './queries';
import './alignment.css';

export { allPlansQuery, COMPANY_PLAN_TARGET, nodePlanQuery, type PlanRef };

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
  loading = false,
  error = false,
  onRetry,
  addClass = 'al-add-quiet',
  addIcon = 'plus',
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
  /** Plans query is still pending with no cached plan yet: show a subtle placeholder, never `+`. */
  loading?: boolean;
  /** Plans query failed with no cached plan yet: show a non-destructive retry control, never `+`. */
  error?: boolean;
  onRetry?: () => void;
  /** A compact `+`'s class and icon, where a row shows the page icon for a plan not written yet. */
  addClass?: string;
  addIcon?: 'plus' | 'file';
}) {
  const [open, setOpen] = useState(false);
  const [words, setWords] = useState('');
  const pages = useQuery({ ...pickablePagesQuery, enabled: open && maySet && !plan && !loading && !error });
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
  if (loading) {
    return <span className={compact ? `${className}-skel is-compact` : `${className}-skel`} role="status" aria-label={`Loading ${label.toLowerCase()}`} />;
  }
  if (error) {
    return (
      <button
        type="button"
        className={compact ? `${className}-retry is-compact` : `${className}-retry`}
        onClick={onRetry}
        aria-label={`Retry loading ${label.toLowerCase()}`}
        title={`Couldn't load ${label.toLowerCase()}`}
      >
        Retry
      </button>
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
          <button type="button" className={addClass} data-target={`plan-add:${target}`} aria-label={`Add plan for ${ownerName ?? 'this teammate'}`} title="Add plan">
            <Icon name={addIcon} />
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
