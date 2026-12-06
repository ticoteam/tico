import { describe, expect, it } from 'vitest';
import type { MenuNode } from '@/shell/Menu';
import { deskSlot, flatOrg, isInbox, lightsOf, pingsOf } from './model';

const mate = (id: string, kids: MenuNode[] = []): MenuNode => ({
  kind: 'mate',
  key: id,
  mate: { id, name: id, short: id.slice(0, 2), hue: 0, kind: 'agent', to: `/team/${id}` },
  kids,
  size: kids.length,
});

describe('the desk', () => {
  it('opens Tasks, a call and Settings wide, the chat alone at the root, and every other page as the panel', () => {
    expect(deskSlot('/')).toBe('none');
    expect(deskSlot('/next')).toBe('none');
    for (const p of ['/tasks', '/tasks/launch/3', '/needs-you', '/inbox', '/call/r1', '/settings/account', '/next/roadmap']) expect(deskSlot(p)).toBe('wide');
    for (const p of ['/company', '/company/strategy', '/library/files', '/alignment', '/calendar', '/threads', '/team/ana', '/rules']) expect(deskSlot(p)).toBe('panel');
  });

  it('turns the chat column into the Inbox at /inbox alone', () => {
    for (const p of ['/inbox', '/next/inbox']) expect(isInbox(p)).toBe(true);
    for (const p of ['/', '/tasks', '/inboxes', '/settings/inbox']) expect(isInbox(p)).toBe(false);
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

  it('lights the pinged, half lights each one’s boss unless lit itself, and leaves the rest dim', () => {
    const org = [mate('bot:gm', [mate('bot:em', [mate('bot:b1'), mate('bot:b2')]), mate('bot:fo')]), mate('bot:solo')];
    const lights = lightsOf(org, new Map([['bot:b1', 'work'], ['bot:fo', 'ask'], ['bot:em', 'done']]));
    expect(Object.fromEntries(lights)).toEqual({
      'bot:gm': 'boss',
      'bot:em': { lit: 'done' },
      'bot:b1': { lit: 'work' },
      'bot:b2': null,
      'bot:fo': { lit: 'ask' },
      'bot:solo': null,
    });
    expect([...lightsOf(org, new Map()).values()].every((l) => l === null)).toBe(true);
  });

  it('draws the whole chart top to bottom with each row’s depth', () => {
    const org = [mate('a', [mate('b', [mate('c')])]), mate('d')];
    expect(flatOrg(org).map((r) => `${r.node.key}${r.depth}`)).toEqual(['a0', 'b1', 'c2', 'd0']);
  });
});
