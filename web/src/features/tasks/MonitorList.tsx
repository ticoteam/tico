import { useState } from 'react';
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

const hasExtraCond = (cond: Record<string, unknown>): boolean =>
  Object.keys(cond).some((k) => k !== 'label' && cond[k] !== undefined && cond[k] !== null && cond[k] !== '');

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
  inherited?: readonly { rule: WatchDraft; source: string; onJump?: () => void }[];
  editable: boolean;
  ownerName?: string;
  ownerIsAgent?: boolean;
  managerName?: string;
  managerIsAgent?: boolean;
  onChange: (next: WatchEdits) => void;
}

export function MonitorList({
  saved,
  edits,
  loading = false,
  inherited = [],
  editable,
  ownerName,
  ownerIsAgent,
  managerName,
  managerIsAgent,
  onChange,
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

  const hasAny = inherited.length > 0 || rules.length > 0;

  const renderCondition = (rule: WatchDraft) => {
    if (rule.ask.trim()) return <span className="sp-mc-if">{rule.ask}</span>;
    if (hasExtraCond(rule.cond)) return <span className="sp-mc-if is-free">Runs when conditions match (free)</span>;
    return <span className="sp-mc-if is-free">Always runs (free)</span>;
  };

  return (
    <section className="sp-blk" aria-label="Rules">
      <header className="sp-blk-h">
        <h4>Rules</h4>
        <span className="grow" />
        {canMutate && (
          <button type="button" className="sf-add" onClick={addRule} data-target="rules:add">
            <Icon name="plus" />
            <span>Add</span>
          </button>
        )}
      </header>
      <div className="sp-mcs">
        {loading && !hasAny && (
          <p className="sf-none" role="status">
            Loading…
          </p>
        )}
        {!loading && !hasAny && <p className="sf-none">None</p>}
        {inherited.map(({ rule, source, onJump }) => {
          const tag = tagOf(rule.cond);
          return (
            <div key={`inh:${rule.k}`} className="sp-mc">
              <div className="sp-mc-main">
                <div className="sp-mc-top">
                  <span>{whenLabel(rule)}</span>
                  {tag && <span className="sp-mc-tag">#{tag}</span>}
                  <span className="sp-mc-arr" aria-hidden="true">
                    →
                  </span>
                  <span>{doLabel(rule.do, labelOpts)}</span>
                  {onJump ? (
                    <button
                      type="button"
                      className="sp-mc-src"
                      title={`Set on ${source}: edit or remove it there`}
                      onClick={onJump}
                    >
                      {source}
                    </button>
                  ) : (
                    <span className="sp-mc-src">{source}</span>
                  )}
                </div>
                {renderCondition(rule)}
              </div>
              {onJump && (
                <span className="sp-mc-tools">
                  <IconButton icon="edit" label={`Edit in ${source}`} size="sm" quiet onClick={onJump} />
                </span>
              )}
            </div>
          );
        })}
        {rules.map((rule) => {
          const tag = tagOf(rule.cond);
          const rowEditable = canMutate && rule.canEdit;
          const doOptions: readonly [WatchDoKind, string][] =
            rule.do === 'file' ? [...DO_KINDS, ['file', 'Create task']] : DO_KINDS;
          return editingKey === rule.k && rowEditable ? (
            <div key={rule.k} className="sp-ml-edit" data-target={`rule-edit:${rule.k}`}>
              <div className="sp-ml-row">
                <span className="sp-ml-lab">When</span>
                <span className="sp-me-word">After</span>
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
              <div className="sp-ml-row">
                <span className="sp-ml-lab">Do</span>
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
              <div className="sp-ml-row">
                <span className="sp-ml-lab">Only if</span>
                <textarea
                  className="sp-inl-area"
                  rows={2}
                  aria-label="Only if"
                  placeholder="Optional — leave blank to always run"
                  value={rule.ask}
                  onChange={(e) => patchRule(rule, { ask: e.target.value.slice(0, 500) })}
                />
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
            <div key={rule.k} className="sp-mc" data-target={`rule:${rule.k}`}>
              <div className="sp-mc-main">
                <div className="sp-mc-top">
                  <span>{whenLabel(rule)}</span>
                  {tag && <span className="sp-mc-tag">#{tag}</span>}
                  <span className="sp-mc-arr" aria-hidden="true">
                    →
                  </span>
                  <span>{doLabel(rule.do, labelOpts)}</span>
                </div>
                {renderCondition(rule)}
              </div>
              {rowEditable && (
                <span className="sp-mc-tools">
                  <IconButton icon="edit" label="Edit rule" size="sm" quiet onClick={() => setEditingKey(rule.k)} />
                  <IconButton icon="close" label="Remove rule" size="sm" quiet onClick={() => removeRule(rule)} />
                </span>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}
