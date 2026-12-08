import { useState, type ReactNode, type Ref } from 'react';
import {
  retireMonitor,
  saveMonitor,
  type MonitorRule,
  type StagePreviewWatchRuleDraft,
} from '@/features/routines/routing';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { newId } from '@/lib';

export type WatchWhenKind = 'quiet' | 'in_stage' | 'waiting_person';
export type WatchDoKind = 'wake_owner' | 'tell_manager' | 'leave_alone' | 'file';

export interface WatchDraft {
  k: string;
  id?: string;
  revision?: number;
  name: string;
  when: { kind: WatchWhenKind; hours: number };
  /** Full condition map preserved from the server (`turn`, `owner_kind`, `label`, etc.). */
  cond: Record<string, unknown>;
  ask: string;
  do: WatchDoKind;
  canEdit: boolean;
}

/** Explicit user mutations on a place's Rules so late-arriving reads are never retired and partial retries never duplicate. */
export interface WatchEdits {
  added: WatchDraft[];
  edited: Record<string, WatchDraft>;
  removed: Record<string, number | undefined>;
}

export const EMPTY_WATCH_EDITS: WatchEdits = { added: [], edited: {}, removed: {} };

export function hasWatchEdits(e: WatchEdits): boolean {
  return e.added.length > 0 || Object.keys(e.edited).length > 0 || Object.keys(e.removed).length > 0;
}

const WHEN_KINDS: readonly [WatchWhenKind, string][] = [
  ['quiet', 'hours quiet'],
  ['in_stage', 'hours in stage'],
  ['waiting_person', 'hours waiting on a person'],
];

const DO_KINDS: readonly [WatchDoKind, string][] = [
  ['wake_owner', 'Wake owner'],
  ['tell_manager', 'Wake manager'],
  ['leave_alone', 'Leave alone'],
];

const asWhenKind = (v: unknown): WatchWhenKind =>
  v === 'in_stage' || v === 'waiting_person' ? v : 'quiet';

const asDoKind = (v: unknown): WatchDoKind =>
  v === 'tell_manager' || v === 'leave_alone' || v === 'file' ? v : 'wake_owner';

const tagOf = (cond: Record<string, unknown>): string => (typeof cond.label === 'string' ? cond.label : '');

const withTag = (cond: Record<string, unknown>, label: string): Record<string, unknown> => {
  const next = { ...cond };
  if (label.trim()) next.label = label.trim();
  else delete next.label;
  return next;
};

/** A rule's tag filter and question, for the line of one with no edit view here (read-only, or set elsewhere). */
const ruleHint = (rule: WatchDraft): string | undefined => {
  const tag = tagOf(rule.cond);
  const parts = [tag && `Tag ${tag}`, rule.ask.trim() && `Only if: ${rule.ask.trim()}`].filter(Boolean);
  return parts.length ? parts.join('. ') : undefined;
};

export function watchDraftFromRule(r: MonitorRule): WatchDraft {
  const timer = r.timer ?? { kind: 'quiet', hours: 2 };
  const cond = r.cond && typeof r.cond === 'object' ? { ...r.cond } : {};
  return {
    k: r.id,
    id: r.id,
    revision: r.revision,
    name: r.name || 'Rule',
    when: { kind: asWhenKind(timer.kind), hours: Number(timer.hours) > 0 ? Number(timer.hours) : 2 },
    cond,
    ask: r.ask ?? '',
    do: asDoKind(r.do),
    canEdit: r.can_edit !== false,
  };
}

export function applyWatchEdits(saved: readonly WatchDraft[], edits: WatchEdits): WatchDraft[] {
  const out: WatchDraft[] = [];
  for (const r of saved) {
    if (r.id && r.id in edits.removed) continue;
    out.push((r.id && edits.edited[r.id]) || r);
  }
  return [...out, ...edits.added];
}

export function toPreviewWatchRule(w: WatchDraft): StagePreviewWatchRuleDraft | null {
  if (w.do === 'file') return null;
  return {
    ...(w.id ? { id: w.id } : {}),
    name: w.name || 'Rule',
    ask: w.ask.trim(),
    do: w.do,
    timer: { kind: w.when.kind, hours: w.when.hours },
    cond: { ...w.cond },
  };
}

/**
 * Commit explicit WatchEdits incrementally: after each rule succeeds, `onCommit` clears it from `edits` so retrying
 * after a partial failure never duplicates a newly created rule or re-retires a removed one. When a save or retire
 * conflicts (`rule_changed`), `refreshRules` reloads current server revisions into the retained draft so a retry can
 * succeed without discarding edits.
 */
export async function syncWatchRules(
  on: string,
  edits: WatchEdits,
  onCommit: (update: (prev: WatchEdits) => WatchEdits) => void,
  refreshRules?: () => Promise<readonly MonitorRule[]>,
): Promise<void> {
  const syncRevisions = async () => {
    if (!refreshRules) return;
    const fresh = await refreshRules().catch(() => null);
    if (!fresh) return;
    const revById = new Map(fresh.map((r) => [r.id, r.revision]));
    onCommit((prev) => {
      const edited: Record<string, WatchDraft> = {};
      for (const [id, draft] of Object.entries(prev.edited)) {
        const rev = revById.get(id);
        edited[id] = rev !== undefined ? { ...draft, revision: rev } : draft;
      }
      const removed: Record<string, number | undefined> = {};
      for (const [id] of Object.entries(prev.removed)) {
        if (revById.has(id)) removed[id] = revById.get(id);
      }
      return { ...prev, edited, removed };
    });
  };
  const isRuleChanged = (e: unknown): boolean =>
    typeof e === 'object' && e !== null && 'code' in e && (e as { code?: unknown }).code === 'rule_changed';
  for (const [id, revision] of Object.entries(edits.removed)) {
    try {
      await retireMonitor(id, revision);
    } catch (e) {
      if (isRuleChanged(e)) await syncRevisions();
      throw e;
    }
    onCommit((prev) => {
      const removed = { ...prev.removed };
      delete removed[id];
      return { ...prev, removed };
    });
  }
  for (const [id, cur] of Object.entries(edits.edited)) {
    const autoName = cur.name && cur.name !== 'Rule' ? cur.name : whenLabel(cur);
    try {
      await saveMonitor(on, {
        monitor_id: id,
        revision: cur.revision,
        name: autoName.slice(0, 180),
        ask: cur.ask.trim(),
        do: cur.do,
        timer: { kind: cur.when.kind, hours: cur.when.hours > 0 ? cur.when.hours : 1 },
        cond: { ...cur.cond },
      });
    } catch (e) {
      if (isRuleChanged(e)) await syncRevisions();
      throw e;
    }
    onCommit((prev) => {
      const edited = { ...prev.edited };
      delete edited[id];
      return { ...prev, edited };
    });
  }
  for (const cur of edits.added) {
    const autoName = cur.name && cur.name !== 'Rule' ? cur.name : whenLabel(cur);
    await saveMonitor(
      on,
      {
        name: autoName.slice(0, 180),
        ask: cur.ask.trim(),
        do: cur.do,
        timer: { kind: cur.when.kind, hours: cur.when.hours > 0 ? cur.when.hours : 1 },
        cond: { ...cur.cond },
      },
      { idempotencyKey: `monitor-add:${on}:${cur.k}` },
    );
    onCommit((prev) => ({
      ...prev,
      added: prev.added.filter((a) => a.k !== cur.k),
    }));
  }
}

export function whenLabel(w: Pick<WatchDraft, 'when'>): string {
  const h = w.when.hours;
  if (w.when.kind === 'in_stage') return `After ${h} h in stage`;
  if (w.when.kind === 'waiting_person') return `After ${h} h waiting on a person`;
  return `After ${h} h quiet`;
}

export function doLabel(
  action: WatchDoKind,
  opts: { ownerName?: string; ownerIsAgent?: boolean; managerName?: string; managerIsAgent?: boolean },
): string {
  if (action === 'file') return 'Create task';
  if (action === 'leave_alone') return 'Leave alone';
  if (action === 'tell_manager') return opts.managerName ? `Wake ${opts.managerName}` : 'Wake manager';
  if (opts.ownerName) {
    if (!opts.ownerIsAgent) return `Show as waiting on ${opts.ownerName}`;
    if (opts.managerName && opts.managerIsAgent && opts.managerName !== opts.ownerName) {
      return `Wake ${opts.ownerName}, then ${opts.managerName}`;
    }
    return `Wake ${opts.ownerName}`;
  }
  return opts.managerName && opts.managerIsAgent ? `Wake owner, then ${opts.managerName}` : 'Wake owner';
}

interface MonitorListProps {
  saved: readonly WatchDraft[];
  edits: WatchEdits;
  loading?: boolean;
  editable: boolean;
  ownerName?: string;
  ownerIsAgent?: boolean;
  managerName?: string;
  managerIsAgent?: boolean;
  onChange: (next: WatchEdits) => void;
  /** More rules acting while a task is here that this list does not edit (an agent's snooze, the board's, the company's). */
  extra?: ReactNode;
}

export function MonitorList({
  saved,
  edits,
  loading = false,
  editable,
  ownerName,
  ownerIsAgent,
  managerName,
  managerIsAgent,
  onChange,
  extra,
}: MonitorListProps) {
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [tagInputFor, setTagInputFor] = useState<string | null>(null);
  const labelOpts = { ownerName, ownerIsAgent, managerName, managerIsAgent };
  const rules = applyWatchEdits(saved, edits);
  const canMutate = editable && !loading;

  const addRule = () => {
    const k = `new:${newId()}`;
    const next: WatchDraft = {
      k,
      name: 'Rule',
      when: { kind: 'quiet', hours: 4 },
      cond: {},
      ask: '',
      do: 'wake_owner',
      canEdit: true,
    };
    onChange({ ...edits, added: [...edits.added, next] });
    setEditingKey(k);
  };

  const patchRule = (target: WatchDraft, patch: Partial<WatchDraft>) => {
    const updated: WatchDraft = { ...target, ...patch };
    if (target.id) {
      onChange({ ...edits, edited: { ...edits.edited, [target.id]: updated } });
    } else {
      onChange({ ...edits, added: edits.added.map((r) => (r.k === target.k ? updated : r)) });
    }
  };

  const removeRule = (target: WatchDraft) => {
    if (target.id) {
      const edited = { ...edits.edited };
      delete edited[target.id];
      onChange({
        ...edits,
        edited,
        removed: { ...edits.removed, [target.id]: target.revision },
      });
    } else {
      onChange({ ...edits, added: edits.added.filter((r) => r.k !== target.k) });
    }
    if (editingKey === target.k) setEditingKey(null);
  };

  const hasAny = rules.length > 0;

  // One line a rule ("After 2 h quiet → Wake owner"); its tag filter and question are in its edit view only.
  return (
    <section className="sp-blk" aria-label="When stuck">
      <BlockHead title="When stuck">
        {canMutate && <IconButton icon="plus" label="Add to When stuck" size="sm" quiet className="sp-tb" onClick={addRule} data-target="rules:add" />}
      </BlockHead>
      {loading && !hasAny && (
        <p className="sf-none" role="status">
          Loading…
        </p>
      )}
      {hasAny && (
        <div className="sp-box">
          {rules.map((rule) => {
            const tag = tagOf(rule.cond);
            const rowEditable = canMutate && rule.canEdit;
            const what = whenLabel(rule);
            const doOptions: readonly [WatchDoKind, string][] =
              rule.do === 'file' ? [...DO_KINDS, ['file', 'Create task']] : DO_KINDS;
            return editingKey === rule.k && rowEditable ? (
              <div key={rule.k} className="sp-ml-edit" data-target={`rule-edit:${rule.k}`}>
                <span className="sp-ml-lab">After</span>
                <div className="sp-ml-row">
                  <input
                    type="number"
                    min={0.5}
                    step="any"
                    className="sp-inl-input sp-hrs"
                    aria-label="Hours"
                    value={rule.when.hours}
                    onChange={(e) => {
                      const n = Number(e.target.value);
                      patchRule(rule, { when: { ...rule.when, hours: Number.isFinite(n) && n > 0 ? n : 1 } });
                    }}
                  />
                  <select
                    className="sp-inl-select"
                    aria-label="When"
                    value={rule.when.kind}
                    onChange={(e) => patchRule(rule, { when: { ...rule.when, kind: asWhenKind(e.target.value) } })}
                  >
                    {WHEN_KINDS.map(([v, label]) => (
                      <option key={v} value={v}>
                        {label}
                      </option>
                    ))}
                  </select>
                  {tag ? (
                    <span className="sf-chip">
                      <span>{tag}</span>
                      <button
                        type="button"
                        className="sf-x"
                        aria-label="Remove tag filter"
                        onClick={() => {
                          patchRule(rule, { cond: withTag(rule.cond, '') });
                          setTagInputFor(null);
                        }}
                      >
                        <Icon name="close" />
                      </button>
                    </span>
                  ) : tagInputFor === rule.k ? (
                    <input
                      className="sp-inl-input sp-tagin"
                      aria-label="Tag filter"
                      placeholder="tag"
                      value={tag}
                      autoFocus
                      onChange={(e) => patchRule(rule, { cond: withTag(rule.cond, e.target.value.replace(/\s+/g, '')) })}
                      onBlur={() => {
                        if (!tag.trim()) setTagInputFor(null);
                      }}
                    />
                  ) : (
                    <button type="button" className="sf-add" onClick={() => setTagInputFor(rule.k)}>
                      <Icon name="plus" />
                      <span>Tag filter</span>
                    </button>
                  )}
                </div>
                <span className="sp-ml-lab">Only if</span>
                <textarea
                  className="sp-inl-area"
                  rows={2}
                  aria-label="Only if"
                  placeholder="Optional — leave blank to always run"
                  value={rule.ask}
                  onChange={(e) => patchRule(rule, { ask: e.target.value.slice(0, 500) })}
                />
                <span className="sp-ml-lab">Do</span>
                <div className="sp-ml-row">
                  <select
                    className="sp-inl-select"
                    aria-label="Do"
                    value={rule.do}
                    onChange={(e) => patchRule(rule, { do: asDoKind(e.target.value) })}
                  >
                    {doOptions.map(([v, label]) => (
                      <option key={v} value={v}>
                        {label}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="sp-ml-acts">
                  <button type="button" className="sp-mini danger" onClick={() => removeRule(rule)}>
                    Remove
                  </button>
                  <span className="grow" />
                  <button type="button" className="sp-mini" onClick={() => setEditingKey(null)}>
                    Done
                  </button>
                </div>
              </div>
            ) : (
              <StageLine
                key={rule.k}
                what={what}
                target={`rule:${rule.k}`}
                title={rowEditable ? undefined : ruleHint(rule)}
                locked={canMutate && !rule.canEdit}
                onEdit={rowEditable ? () => setEditingKey(rule.k) : undefined}
                onRemove={rowEditable ? () => removeRule(rule) : undefined}
              >
                <span className="sp-ln-when">
                  <span className="sp-ln-w">After</span> {what.replace(/^After /, '')}
                </span>{' '}
                <span className="sp-ln-w" aria-hidden="true">
                  →
                </span>{' '}
                {doLabel(rule.do, labelOpts)}
              </StageLine>
            );
          })}
        </div>
      )}
      {extra}
    </section>
  );
}

/** A block's heading with its "+" at the right end. */
export function BlockHead({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <header className="sp-blk-h">
      <h4>{title}</h4>
      <span className="grow" />
      {children}
    </header>
  );
}

/**
 * One line in a block's box: its words, then a pencil (only with something to edit) and an ×, always in view. A line
 * nobody may change here shows a lock instead.
 */
export function StageLine({
  what,
  children,
  title,
  target,
  locked = false,
  onEdit,
  onRemove,
  removeTarget,
  off = false,
  editRef,
}: {
  /** What the line is, for its buttons' names: "Edit <what>", "Remove <what>". */
  what: string;
  children: ReactNode;
  title?: string;
  target?: string;
  locked?: boolean;
  onEdit?: () => void;
  onRemove?: () => void;
  removeTarget?: string;
  /** Kept but not acting (a Skip if the stage cannot carry). */
  off?: boolean;
  /** The pencil, for focus to come back to when an edit closes. */
  editRef?: Ref<HTMLButtonElement>;
}) {
  return (
    <div className={off ? 'sp-ln is-off' : 'sp-ln'} title={title} data-target={target}>
      <span className="sp-ln-t">{children}</span>
      {locked ? (
        <span className="sp-ln-lock" role="img" aria-label={`${what} is locked`}>
          <Icon name="lock" />
        </span>
      ) : (
        <>
          {onEdit && <IconButton ref={editRef} icon="edit" label={`Edit ${what}`} size="sm" quiet className="sp-tb" onClick={onEdit} />}
          {onRemove && (
            <IconButton icon="close" label={`Remove ${what}`} size="sm" quiet className="sp-tb" onClick={onRemove} data-target={removeTarget} />
          )}
        </>
      )}
    </div>
  );
}
