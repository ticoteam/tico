import { describe, expect, it } from 'vitest';
import type { MenuNode } from '@/shell/Menu';
import { byUrgency, flatOrg, isInbox, pingsOf, railPage, recentMates, SECTIONS, sectionOf, sectionPageOf, teammateOf } from './model';

const mate = (id: string, kids: MenuNode[] = []): MenuNode => ({
  kind: 'mate',
  key: id,
  mate: { id, name: id, short: id.slice(0, 2), hue: 0, kind: 'agent', to: `/team/${id}` },
  kids,
  size: kids.length,
});

describe('the desk', () => {
  it('names the stage by the first part of the address; the Assistant at the root', () => {
    expect(railPage('/')).toBe('');
    expect(railPage('/next')).toBe('');
    expect(railPage('/tasks/launch/3')).toBe('tasks');
    expect(railPage('/next/tags')).toBe('tags');
    expect(railPage('/company/finance')).toBe('company');
  });

  it('puts each page in its section, by the longest address that starts it, and nothing else in any', () => {
    const of = (p: string) => sectionOf(p)?.id;
    for (const p of ['/alignment', '/rules', '/permissions', '/limits', '/improve']) expect(of(p)).toBe('alignment');
    for (const p of ['/company/routines', '/company/routines/r1', '/company/listening', '/next/company/listening']) expect(of(p)).toBe('automations');
    expect(of('/calendar')).toBe('calendar');
    for (const p of ['/library', '/library/tools', '/library/files', '/library/skills', '/library/doc-1']) expect(of(p)).toBe('library');
    for (const p of ['/company', '/company/', '/company/finance', '/company/risk/disputes', '/library/contacts', '/company/usage']) expect(of(p)).toBe('company');
    for (const p of ['/', '/tasks', '/team', '/team/ava', '/inbox', '/settings', '/companyx', '/rulesx']) expect(of(p)).toBeUndefined();
  });

  it('marks the open page in its strip: Overview at /company alone, a deeper page by the page it is under', () => {
    const tab = (p: string) => sectionPageOf(p)?.label;
    expect(tab('/company')).toBe('Overview');
    expect(tab('/company/risk/disputes')).toBe('Risk');
    expect(tab('/library/contacts')).toBe('Contacts');
    expect(tab('/alignment')).toBe('Goals & Plans');
    expect(tab('/improve')).toBe('Suggestions');
    expect(tab('/permissions')).toBe('Access & Budgets');
    // Limits lives inside Access & Budgets: its old address lights the same tab
    expect(tab('/limits')).toBe('Access & Budgets');
    expect(tab('/rules')).toBe('Rules');
    expect(tab('/library/tools')).toBe('Apps');
    expect(tab('/library/files')).toBe('Files');
    expect(tab('/library/doc-1')).toBeUndefined();
    expect(tab('/calendar')).toBeUndefined();
  });

  it('holds the sections in the rail’s order, Suggestions’ count on its Alignment tab, Calendar with no strip', () => {
    expect(SECTIONS.map((s) => [s.label, s.to, s.pages.map((p) => p.label).join(' | ')])).toEqual([
      ['Alignment', '/alignment', 'Goals & Plans | Rules | Access & Budgets | Suggestions'],
      ['Automations', '/company/routines', 'Routines | Listening'],
      ['Calendar', '/calendar', ''],
      ['Library', '/library', 'Apps | Files | Skills'],
      ['Company', '/company', 'Overview | Finance | Products | Risk | Contacts | Usage'],
    ]);
    expect(SECTIONS.flatMap((s) => s.pages.filter((p) => p.count).map((p) => `${s.id}:${p.label}:${p.count}`))).toEqual(['alignment:Suggestions:improve']);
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

  it('puts the faces that wait on you first, then who works, then who is done, each in the thread’s own order', () => {
    const pings = new Map([['d1', 'done'], ['w1', 'work'], ['a1', 'ask'], ['d2', 'done'], ['a2', 'ask'], ['w2', 'work']] as const);
    expect(byUrgency(pings).map(([id]) => id)).toEqual(['a1', 'a2', 'w1', 'w2', 'd1', 'd2']);
  });

  it('draws the whole chart top to bottom with each row’s depth', () => {
    const org = [mate('a', [mate('b', [mate('c')])]), mate('d')];
    expect(flatOrg(org).map((r) => `${r.node.key}${r.depth}`)).toEqual(['a0', 'b1', 'c2', 'd0']);
  });

  it('leaves out the rows under a closed row, the closed row itself kept', () => {
    const org = [mate('a', [mate('b', [mate('c')])]), mate('d')];
    expect(flatOrg(org, (k) => k === 'b').map((r) => r.node.key)).toEqual(['a', 'b', 'd']);
    expect(flatOrg(org, (k) => k === 'a').map((r) => r.node.key)).toEqual(['a', 'd']);
  });

  it('lists each teammate once for Recent, the latest of a DM or an opened view first, the rest in the chart’s order', () => {
    // d shows twice (under a and on its own); c was written with, b's view opened later; a and d have no time
    const org = [mate('a', [mate('b'), mate('d')]), mate('c'), mate('d')];
    const order = recentMates(org, new Map([['c', 100], ['b', 50]]), { '/team/b': 200 }).map((m) => m.id);
    expect(order).toEqual(['b', 'c', 'a', 'd']);
  });
});
