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
export type WatchDoKind = 'wake_owner' | 'tell_manager' | 'leave_alone';

export interface WatchDraft {
  k: string;
  id?: string;
  revision?: number;
  name: string;
  when: { kind: WatchWhenKind; hours: number };
  tag: string;
  ask: string;
  do: WatchDoKind;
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
  v === 'tell_manager' || v === 'leave_alone' ? v : 'wake_owner';

export function watchDraftFromRule(r: MonitorRule): WatchDraft {
  const timer = r.timer ?? { kind: 'quiet', hours: 2 };
  const label = typeof r.cond?.label === 'string' ? r.cond.label : '';
  return {
    k: r.id,
    id: r.id,
    revision: r.revision,
    name: r.name || 'Rule',
    when: { kind: asWhenKind(timer.kind), hours: Number(timer.hours) > 0 ? Number(timer.hours) : 2 },
    tag: label,
    ask: r.ask ?? '',
    do: asDoKind(r.do),
  };
}

export function toPreviewWatchRule(w: WatchDraft): StagePreviewWatchRuleDraft {
  return {
    ...(w.id ? { id: w.id } : {}),
    name: w.name || 'Rule',
    ask: w.ask.trim(),
    do: w.do,
    timer: { kind: w.when.kind, hours: w.when.hours },
    cond: w.tag.trim() ? { label: w.tag.trim() } : {},
  };
}

export function watchSame(a: readonly WatchDraft[], b: readonly WatchDraft[]): boolean {
  const norm = (list: readonly WatchDraft[]) =>
    list.map((w) => ({
      id: w.id ?? '',
      kind: w.when.kind,
      hours: w.when.hours,
      tag: w.tag.trim(),
      ask: w.ask.trim(),
      do: w.do,
    }));
  return JSON.stringify(norm(a)) === JSON.stringify(norm(b));
}

export async function syncWatchRules(
  on: string,
  saved: readonly WatchDraft[],
  draft: readonly WatchDraft[],
): Promise<void> {
  const draftIds = new Set(draft.map((w) => w.id).filter(Boolean));
  const savedById = new Map(saved.filter((w) => w.id).map((w) => [w.id!, w]));

  // Retire removed rules first
  for (const old of saved) {
    if (old.id && !draftIds.has(old.id)) {
      await retireMonitor(old.id, old.revision);
    }
  }
  // Save added or changed rules
  for (const cur of draft) {
    const prev = cur.id ? savedById.get(cur.id) : undefined;
    const changed =
      !prev ||
      prev.when.kind !== cur.when.kind ||
      prev.when.hours !== cur.when.hours ||
      prev.tag.trim() !== cur.tag.trim() ||
      prev.ask.trim() !== cur.ask.trim() ||
      prev.do !== cur.do;
    if (!changed) continue;
    const autoName = cur.name && cur.name !== 'Rule' ? cur.name : whenLabel(cur);
    await saveMonitor(on, {
      ...(cur.id ? { monitor_id: cur.id, revision: cur.revision } : {}),
      name: autoName.slice(0, 180),
      ask: cur.ask.trim(),
      do: cur.do,
      timer: { kind: cur.when.kind, hours: cur.when.hours > 0 ? cur.when.hours : 1 },
      cond: cur.tag.trim() ? { label: cur.tag.trim() } : {},
    });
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
  rules: readonly WatchDraft[];
  inherited?: readonly { rule: WatchDraft; source: string; onJump?: () => void }[];
  editable: boolean;
  ownerName?: string;
  ownerIsAgent?: boolean;
  managerName?: string;
  managerIsAgent?: boolean;
  onChange: (next: WatchDraft[]) => void;
}

export function MonitorList({
  rules,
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

  const addRule = () => {
    const k = `new:${newId()}`;
    const next: WatchDraft = {
      k,
      name: 'Rule',
      when: { kind: 'quiet', hours: 4 },
      tag: '',
      ask: '',
      do: 'wake_owner',
    };
    onChange([...rules, next]);
    setEditingKey(k);
  };

  const patchRule = (k: string, patch: Partial<WatchDraft>) => {
    onChange(rules.map((r) => (r.k === k ? { ...r, ...patch } : r)));
  };

  const removeRule = (k: string) => {
    onChange(rules.filter((r) => r.k !== k));
    if (editingKey === k) setEditingKey(null);
  };

  const hasAny = inherited.length > 0 || rules.length > 0;

  return (
    <section className="sp-blk" aria-label="Rules">
      <header className="sp-blk-h">
        <h4>Rules</h4>
        <span className="grow" />
        {editable && (
          <button type="button" className="sf-add" onClick={addRule} data-target="rules:add">
            <Icon name="plus" />
            <span>Add</span>
          </button>
        )}
      </header>
      <div className="sp-mcs">
        {!hasAny && <p className="sf-none">None</p>}
        {inherited.map(({ rule, source, onJump }) => (
          <div key={`inh:${rule.k}`} className="sp-mc">
            <div className="sp-mc-main">
              <div className="sp-mc-top">
                <span>{whenLabel(rule)}</span>
                {rule.tag && <span className="sp-mc-tag">#{rule.tag}</span>}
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
              {rule.ask.trim() ? (
                <span className="sp-mc-if">{rule.ask}</span>
              ) : (
                <span className="sp-mc-if is-free">Always runs (free)</span>
              )}
            </div>
            {onJump && (
              <span className="sp-mc-tools">
                <IconButton icon="edit" label={`Edit in ${source}`} size="sm" quiet onClick={onJump} />
              </span>
            )}
          </div>
        ))}
        {rules.map((rule) =>
          editingKey === rule.k && editable ? (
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
                    patchRule(rule.k, { when: { ...rule.when, hours: Number.isFinite(n) && n > 0 ? n : 1 } });
                  }}
                />
                <select
                  className="sp-inl-select"
                  aria-label="When"
                  value={rule.when.kind}
                  onChange={(e) => patchRule(rule.k, { when: { ...rule.when, kind: asWhenKind(e.target.value) } })}
                >
                  {WHEN_KINDS.map(([v, label]) => (
                    <option key={v} value={v}>
                      {label}
                    </option>
                  ))}
                </select>
                {rule.tag ? (
                  <span className="sf-chip">
                    <span>{rule.tag}</span>
                    <button
                      type="button"
                      className="sf-x"
                      aria-label="Remove tag filter"
                      onClick={() => {
                        patchRule(rule.k, { tag: '' });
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
                    value={rule.tag}
                    autoFocus
                    onChange={(e) => patchRule(rule.k, { tag: e.target.value.replace(/\s+/g, '') })}
                    onBlur={() => {
                      if (!rule.tag.trim()) setTagInputFor(null);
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
                  onChange={(e) => patchRule(rule.k, { do: asDoKind(e.target.value) })}
                >
                  {DO_KINDS.map(([v, label]) => (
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
                  onChange={(e) => patchRule(rule.k, { ask: e.target.value.slice(0, 500) })}
                />
              </div>
              <div className="sp-ml-acts">
                <button type="button" className="sp-mini danger" onClick={() => removeRule(rule.k)}>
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
                  {rule.tag && <span className="sp-mc-tag">#{rule.tag}</span>}
                  <span className="sp-mc-arr" aria-hidden="true">
                    →
                  </span>
                  <span>{doLabel(rule.do, labelOpts)}</span>
                </div>
                {rule.ask.trim() ? (
                  <span className="sp-mc-if">{rule.ask}</span>
                ) : (
                  <span className="sp-mc-if is-free">Always runs (free)</span>
                )}
              </div>
              {editable && (
                <span className="sp-mc-tools">
                  <IconButton icon="edit" label="Edit rule" size="sm" quiet onClick={() => setEditingKey(rule.k)} />
                  <IconButton icon="close" label="Remove rule" size="sm" quiet onClick={() => removeRule(rule.k)} />
                </span>
              )}
            </div>
          ),
        )}
      </div>
    </section>
  );
}
