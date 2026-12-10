import { describe, expect, it } from 'vitest';
import { changeRows, chartRows, itemsOf } from './model';
import type { ImproveItem, ImproveNode } from './queries';

const node = (kind: ImproveNode['kind'], id: string, parents: string[]): ImproveNode => ({ kind, id, name: id || 'Company', parents, pending: 0, applied: 0 });
const item = (id: string, node_kind: ImproveItem['node_kind'], node_id: string, status: ImproveItem['status'] = 'pending'): ImproveItem =>
  ({ id, node_kind, node_id, status, object: 'org_rule', op: 'add' }) as ImproveItem;

const NODES = [
  node('company', '', []),
  node('pipeline', 'sales', ['company:']),
  node('stage', 'qualify', ['pipeline:sales']),
  node('stage', 'close', ['pipeline:sales']),
  node('bot', 'closer', ['stage:qualify', 'stage:close']),
  node('group', 'bots', ['company:']),
  node('bot', 'helper', ['group:bots']),
];

describe('chartRows', () => {
  it('counts a bot on two stages once in every total above it', () => {
    const rows = chartRows(NODES, [item('a', 'bot', 'closer'), item('b', 'company', ''), item('c', 'bot', 'helper', 'applied')]);
    const byAt = (k: string) => rows.filter((r) => r.key === k);
    expect(byAt('bot:closer')).toHaveLength(2);
    expect(byAt('pipeline:sales')[0]).toMatchObject({ pending: 1, applied: 0 });
    expect(byAt('company:')[0]).toMatchObject({ pending: 2, applied: 1, depth: 0 });
  });

  it('draws the Bots group and its bots quiet, under Company', () => {
    const rows = chartRows(NODES, []);
    expect(rows.find((r) => r.key === 'group:bots')).toMatchObject({ quiet: true, depth: 1 });
    expect(rows.find((r) => r.key === 'bot:helper')).toMatchObject({ quiet: true, depth: 2 });
    expect(rows.find((r) => r.key === 'stage:close')).toMatchObject({ quiet: false, depth: 2 });
  });
});

describe('itemsOf', () => {
  it('lists a node’s own items, pending first', () => {
    const list = itemsOf([item('x', 'company', '', 'applied'), item('y', 'company', ''), item('z', 'bot', 'closer')], 'company:');
    expect(list.map((i) => i.id)).toEqual(['y', 'x']);
  });
});

describe('changeRows', () => {
  it('shows a changed record field by field in words, never as JSON', () => {
    const rows = changeRows({ text: 'Ask first', strict: false, every_hours: 24 }, { text: 'Ask first', strict: true, every_hours: 4, tags: ['a', 'b'] }, 'Setting');
    expect(rows).toEqual([
      { key: 'strict', label: 'Strict', before: 'Off', after: 'On' },
      { key: 'every_hours', label: 'Every hours', before: '24', after: '4' },
      { key: 'tags', label: 'Tags', before: '—', after: 'a, b' },
    ]);
    expect(changeRows(null, 'Log all refunds', 'Company rule')).toEqual([{ key: '', label: 'Company rule', before: '—', after: 'Log all refunds' }]);
    expect(changeRows(null, { rule: { scope: 'sales' } }, 'Setting')[0]!.after).toBe('Scope: sales');
  });
});
