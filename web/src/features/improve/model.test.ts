import { describe, expect, it } from 'vitest';
import { changeRows, historyOf } from './model';
import type { ImproveItem } from './queries';

const item = (id: string, status: ImproveItem['status'], decided_at: string | null): ImproveItem => ({ id, status, decided_at, created_at: '2026-12-01T00:00:00Z' }) as ImproveItem;

describe('historyOf', () => {
  it('keeps applied and undone items, newest decided first, and leaves out what waits or was dismissed', () => {
    const list = historyOf([
      item('old', 'applied', '2026-12-02T00:00:00Z'),
      item('wait', 'pending', null),
      item('gone', 'dismissed', '2026-12-05T00:00:00Z'),
      item('new', 'undone', '2026-12-04T00:00:00Z'),
      item('mid', 'applied', '2026-12-03T00:00:00Z'),
    ]);
    expect(list.map((i) => i.id)).toEqual(['new', 'mid', 'old']);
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
