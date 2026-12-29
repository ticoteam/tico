import type { ImproveItem, ImproveNode } from './queries';

/* Changes: what was applied to how the company runs, and what was undone since, newest first. */

export const keyOf = (n: Pick<ImproveNode, 'kind' | 'id'>) => `${n.kind}:${n.id}`;
export const itemNode = (i: Pick<ImproveItem, 'node_kind' | 'node_id'>) => `${i.node_kind}:${i.node_id}`;

const at = (i: Pick<ImproveItem, 'decided_at' | 'created_at'>) => Date.parse(i.decided_at ?? i.created_at) || 0;

/** The history: applied and undone items, the newest decided first. What waits or was dismissed is not a change. */
export function historyOf(items: readonly ImproveItem[]): ImproveItem[] {
  return items.filter((i) => i.status === 'applied' || i.status === 'undone').sort((a, b) => at(b) - at(a));
}

// keyed by string: a kind the server adds later reads as its own name until it has words here
const WORDS: Record<string, string> = {
  org_rule: 'Company rule',
  stage_rule: 'Stage rule',
  doc: 'Doc',
  setting: 'Setting',
  consider: 'Consider',
  task: 'Task',
};

/** One line of a change: what it touches, what it was and what it becomes, in words. */
export interface ChangeRow {
  key: string;
  label: string;
  before: string;
  after: string;
}

const isRecord = (v: unknown): v is Record<string, unknown> => v !== null && typeof v === 'object' && !Array.isArray(v);

/** "every_hours" as "Every hours". */
const keyWords = (k: string) => {
  const s = k.replace(/[_-]+/g, ' ').trim();
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : 'Value';
};

/** A value as a person reads it: "—" for nothing, On or Off, a list joined, a nested record as "key: value" pairs. */
function valueWords(v: unknown): string {
  if (v === null || v === undefined || v === '') return '—';
  if (typeof v === 'boolean') return v ? 'On' : 'Off';
  if (typeof v === 'string' || typeof v === 'number') return String(v);
  if (Array.isArray(v)) return v.length ? v.map(valueWords).join(', ') : '—';
  if (isRecord(v)) {
    const pairs = Object.entries(v).map(([k, x]) => `${keyWords(k)}: ${valueWords(x)}`);
    return pairs.length ? pairs.join('; ') : '—';
  }
  return String(v);
}

/** A change as labelled rows: a record's fields that differ (all of them when none do), or one row named
    `label` for a single value. Never raw JSON. */
export function changeRows(before: unknown, after: unknown, label: string): ChangeRow[] {
  if (isRecord(before) || isRecord(after)) {
    const b = isRecord(before) ? before : {};
    const a = isRecord(after) ? after : {};
    const rows = [...new Set([...Object.keys(b), ...Object.keys(a)])].map((key) => ({ key, label: keyWords(key), before: valueWords(b[key]), after: valueWords(a[key]) }));
    const changed = rows.filter((r) => r.before !== r.after);
    return changed.length ? changed : rows;
  }
  return [{ key: '', label, before: valueWords(before), after: valueWords(after) }];
}

/** What a change is about, in a word: "Company rule". */
export const objectWords = (o: string) => WORDS[o] ?? keyWords(o);
