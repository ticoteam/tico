import type { ImproveItem, ImproveNode } from './queries';

/* The Improve chart as rows: Company at the top, its shared pipelines, their stages and the bot on each stage, then a
   quiet Bots group for the bots no stage names. A bot on several stages is drawn under each, as one node: its items
   count once in every total above it (strict ownership, never double counted). */

export const keyOf = (n: Pick<ImproveNode, 'kind' | 'id'>) => `${n.kind}:${n.id}`;
export const itemNode = (i: Pick<ImproveItem, 'node_kind' | 'node_id'>) => `${i.node_kind}:${i.node_id}`;

export interface ChartRow {
  /** The node's key, then where it sits: a bot under two stages has two rows with one key. */
  key: string;
  at: string;
  node: ImproveNode;
  depth: number;
  /** Items in it and under it, each once. */
  pending: number;
  applied: number;
  /** The Bots group and the bots in it: drawn quiet. */
  quiet: boolean;
}

const ORDER: Record<ImproveNode['kind'], number> = { company: 0, pipeline: 1, stage: 2, bot: 3, group: 4 };

export function chartRows(nodes: readonly ImproveNode[], items: readonly ImproveItem[]): ChartRow[] {
  const kids = new Map<string, ImproveNode[]>();
  for (const n of nodes) for (const p of n.parents) kids.set(p, [...(kids.get(p) ?? []), n]);
  const under = new Map<string, Set<string>>();
  const reach = (key: string, seen: Set<string>): Set<string> => {
    const known = under.get(key);
    if (known) return known;
    const out = new Set([key]);
    if (seen.has(key)) return out; // a loop in the parents draws each node once
    seen.add(key);
    for (const k of kids.get(key) ?? []) for (const x of reach(keyOf(k), seen)) out.add(x);
    under.set(key, out);
    return out;
  };
  const tally = (key: string) => {
    const keys = reach(key, new Set());
    let pending = 0;
    let applied = 0;
    for (const i of items) {
      if (!keys.has(itemNode(i))) continue;
      if (i.status === 'pending') pending += 1;
      else if (i.status === 'applied') applied += 1;
    }
    return { pending, applied };
  };
  const out: ChartRow[] = [];
  const walk = (n: ImproveNode, depth: number, at: string, quiet: boolean, path: Set<string>) => {
    const key = keyOf(n);
    if (path.has(key)) return;
    const q = quiet || n.kind === 'group';
    out.push({ key, at: `${at}/${key}`, node: n, depth, quiet: q, ...tally(key) });
    const next = new Set(path).add(key);
    const children = [...(kids.get(key) ?? [])].sort((a, b) => ORDER[a.kind] - ORDER[b.kind]);
    for (const k of children) walk(k, depth + 1, `${at}/${key}`, q, next);
  };
  for (const root of nodes.filter((n) => n.parents.length === 0)) walk(root, 0, '', false, new Set());
  return out;
}

/** The items a node's inspector lists: its own, pending first, then the newest decided. */
export function itemsOf(items: readonly ImproveItem[], key: string): ImproveItem[] {
  const rank = (i: ImproveItem) => (i.status === 'pending' ? 0 : 1);
  return items.filter((i) => itemNode(i) === key).sort((a, b) => rank(a) - rank(b));
}

const WORDS: Record<ImproveItem['object'], string> = {
  org_rule: 'Company rule',
  stage_rule: 'Stage rule',
  doc: 'Doc',
  setting: 'Setting',
  consider: 'Consider',
  task: 'Task',
};
const OPS: Record<ImproveItem['op'], string> = { add: 'Add', update: 'Change', retire: 'Retire' };

/** "Retire · Company rule": what the item does, in a person's words. */
export const itemLabel = (i: Pick<ImproveItem, 'object' | 'op'>) => `${OPS[i.op]} · ${WORDS[i.object]}`;

/** The queue's filter: what waits on a person (the default), what was applied, or everything. */
export type QueueShow = 'pending' | 'applied' | 'all';

/** The queue under a filter: waiting first, then the newest decided, in the server's order otherwise. */
export function queueOf(items: readonly ImproveItem[], show: QueueShow): ImproveItem[] {
  const kept = show === 'all' ? [...items] : items.filter((i) => i.status === show);
  const rank = (i: ImproveItem) => (i.status === 'pending' ? 0 : 1);
  return kept.sort((a, b) => rank(a) - rank(b));
}

const STATUS: Record<ImproveItem['status'], string> = { pending: 'Waiting', applied: 'Applied', dismissed: 'Dismissed', undone: 'Undone' };

/** An item's state in a person's words. */
export const statusWord = (s: ImproveItem['status']) => STATUS[s] ?? s;

/** One line of a suggestion's change: what it touches, what it was and what it becomes, in words. */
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
export function valueWords(v: unknown): string {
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

/** A suggestion's change as labelled rows: a record's fields that differ (all of them when none do), or one row named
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

/** What a suggestion is about, in a word: "Company rule". */
export const objectWords = (o: ImproveItem['object']) => WORDS[o];
