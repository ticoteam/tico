import { describe, expect, it } from 'vitest';
import type { MenuNode } from '@/shell/Menu';
import { flatOrg, isInbox, pingsOf, railPage, teammateOf } from './model';

const mate = (id: string, kids: MenuNode[] = []): MenuNode => ({
  kind: 'mate',
  key: id,
  mate: { id, name: id, short: id.slice(0, 2), hue: 0, kind: 'agent', to: `/team/${id}` },
  kids,
  size: kids.length,
});

describe('the desk', () => {
  it('keeps a Workspace maximize per rail page, every address under it sharing it; Team at the root', () => {
    expect(railPage('/')).toBe('');
    expect(railPage('/next')).toBe('');
    expect(railPage('/tasks/launch/3')).toBe('tasks');
    expect(railPage('/next/roadmap')).toBe('roadmap');
    expect(railPage('/company/strategy')).toBe('company');
  });

  it('lights the dock’s Inbox at /inbox alone', () => {
    for (const p of ['/inbox', '/next/inbox']) expect(isInbox(p)).toBe(true);
    for (const p of ['/', '/tasks', '/inboxes', '/settings/inbox']) expect(isInbox(p)).toBe(false);
  });

  it('sends a teammate’s chat address to their view, and leaves a thread’s own (support, a team thread) where it is', () => {
    expect(teammateOf('bot:qa')).toBe('/team/qa');
    expect(teammateOf('agent:em')).toBe('/team/em');
    expect(teammateOf('human:ana b')).toBe('/team/ana%20b');
    for (const c of ['support', 'team:eng', 'room1']) expect(teammateOf(c)).toBeNull();
  });
});

describe('who the thread pings', () => {
  it('takes each owner’s strongest task: waits on you, then open, then done; closed and unowned tasks ping no one', () => {
    const tasks = [
      { id: 't1', owner_id: 'bot:em', status: 'done' },
      { id: 't2', owner_id: 'bot:em', status: 'open' },
      { id: 't3', owner_id: 'bot:fo', status: 'open' },
      { id: 't4', owner_id: 'bot:fo', status: 'done' },
      { id: 't5', owner_id: 'bot:ro', status: 'done' },
      { id: 't6', owner_id: 'bot:lo', status: 'closed' },
      { id: 't7', owner_id: null, status: 'open' },
    ];
    expect(Object.fromEntries(pingsOf(tasks, new Set(['t3'])))).toEqual({ 'bot:em': 'work', 'bot:fo': 'ask', 'bot:ro': 'done' });
    expect(pingsOf(tasks, undefined).get('bot:fo')).toBe('work');
  });

  it('draws the whole chart top to bottom with each row’s depth', () => {
    const org = [mate('a', [mate('b', [mate('c')])]), mate('d')];
    expect(flatOrg(org).map((r) => `${r.node.key}${r.depth}`)).toEqual(['a0', 'b1', 'c2', 'd0']);
  });
});
