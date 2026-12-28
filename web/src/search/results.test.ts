import type { AnyRouter } from '@tanstack/react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import * as z from 'zod/mini';
import type { AnyAction, Ctx } from '@/actions';
// The pieces, not the index, so this test does not load the whole registry.
import { defineAction } from '@/actions/types';
import { defineSearch, type SearchHit } from './providers';
import { forgetRecentViews, forgetTask, forgetView, noteView, setRecentHere } from '@/data';
import { actionHits, bestFirst, empty, gather, highlight, isExact, pillsOf, rank, readRecent, remember, REMOTE_WAIT_MS, score, sharedTitles, shownTitle, type Group } from './results';

const ctx: Ctx = { router: {} as AnyRouter, queryClient: {} as Ctx['queryClient'], via: 'search' };
const goTo = defineAction({
  id: 'shell.goTo',
  title: 'Go to a page',
  kind: 'view',
  input: z.strictObject({ to: z.string() }),
  run: () => {},
  offer: () => [
    { input: { to: '/company/finance' }, title: 'Company, Finance' },
    { input: { to: '/settings' }, title: 'Settings' },
  ],
}) as AnyAction;
const close = defineAction({ id: 'shell.closeChat', title: 'Close the second chat', kind: 'view', input: z.strictObject({}), can: () => false, run: () => {} }) as AnyAction;
const tasks = defineSearch({
  group: 'Tasks',
  order: 1,
  find: (q) => (q.includes('frost') ? [{ key: 'task:7', title: 'Frost dates', run: { id: 'task.open', input: { task: 7 } } }] : []),
});
const broken = defineSearch({ group: 'Files', order: 2, find: () => Promise.reject(new Error('down')) });

describe('search', () => {
  it('marks every matched word, whatever its case', () => {
    expect(highlight('First frost guide', 'FROST')).toEqual([
      { text: 'First ', hit: false },
      { text: 'frost', hit: true },
      { text: ' guide', hit: false },
    ]);
  });

  it('scores a whole name, then its start, then the start of its words, then anywhere; short names first', () => {
    const order = ['Billing', 'Billing Owner', 'Billing API: requests take 6.5 s since the deploy', 'Rental billing', 'Rebilling'];
    const scores = order.map((t) => score(t, 'billing'));
    expect([...scores].sort((a, b) => b - a)).toEqual(scores);
    expect(score('#concierge-main', 'concierge')).toBeGreaterThan(score('Weekly Concierge recap, every Monday', 'concierge'));
    expect(score('#412', '412')).toBe(score('#412', '#412'));
    expect(score('Frost dates', 'frost cloth')).toBe(0);
  });

  it('puts the group with the best answer first, keeps a thing once, and drops an action that only opens it', () => {
    const hit = (key: string, title: string, run: { id: string; input: unknown }, name?: string) => ({ key, title, run, ...(name ? { name } : {}) });
    const groups: Group[] = [
      { name: 'Tasks', hits: [hit('task:1', 'Recheck the billing export', { id: 'task.open', input: { task: 1 } })] },
      { name: 'People', hits: [hit('bot:b', 'Billing Owner', { id: 'shell.goTo', input: { to: '/team/b' } })] },
      { name: 'Pipelines', hits: [hit('pipeline:b', 'Billing', { id: 'tasks.open', input: { pipeline: 'b' } })] },
      { name: 'Company', hits: [hit('pipeline:b2', 'Billing', { id: 'tasks.open', input: { pipeline: 'b' } })] },
      { name: 'Settings', hits: [hit('settings:billing', 'Settings, Billing', { id: 'settings.open', input: { section: 'billing' } }, 'Billing')] },
      {
        name: 'Actions',
        hits: [
          hit('a1', 'Open Billing', { id: 'tasks.open', input: { pipeline: 'b' } }),
          hit('a2', 'Open Billing Owner', { id: 'team.open', input: { who: 'b' } }),
          hit('a3', 'Billing report', { id: 'money.report', input: {} }),
        ],
      },
    ];
    const ranked = rank(groups, 'billing');
    expect(ranked.map((g) => g.name)).toEqual(['Pipelines', 'Settings', 'People', 'Actions', 'Tasks']);
    expect(ranked.find((g) => g.name === 'Actions')?.hits.map((h) => h.title)).toEqual(['Billing report']);
  });

  it('offers actions as rows, skipping what the person cannot do', () => {
    expect(actionHits('fin', [goTo, close], ctx).map((h) => h.title)).toEqual(['Company, Finance']);
    expect(actionHits('close', [goTo, close], ctx)).toEqual([]);
  });

  it('groups providers then actions, and drops a failing provider', async () => {
    const groups = await gather('frost', [tasks, broken], [goTo], ctx, new AbortController().signal);
    expect(groups.map((g) => g.name)).toEqual(['Tasks']);
    const both = await gather('settings', [tasks], [goTo], ctx, new AbortController().signal);
    expect(both.map((g) => [g.name, g.hits.map((h) => h.run)])).toEqual([['Actions', [{ id: 'shell.goTo', input: { to: '/settings' } }]]]);
  });

  it('puts an agent ahead of a person who answers the words as well', async () => {
    const people = defineSearch({
      group: 'People',
      order: 5,
      find: () => [
        { key: 'human:fo', title: 'Finance Owner', run: { id: 'shell.goTo', input: { to: '/team/fo' } } },
        { key: 'bot:fo', title: 'Finance Owner', run: { id: 'shell.goTo', input: { to: '/team/fo-bot' } } },
      ],
    });
    const [group] = await gather('finance', [people], [], ctx, new AbortController().signal);
    expect(group!.hits.map((h) => h.key)).toEqual(['bot:fo', 'human:fo']);
  });

  it('shows providers that share a group as one group, a thing they both find once', async () => {
    const open = (thread: string) => ({ id: 'threads.open', input: { thread } });
    const byName = defineSearch({ group: 'Threads', order: 3, find: () => [{ key: 'thread:a', title: 'Frost dates', run: open('a') }] });
    const bySaid = defineSearch({
      group: 'Threads',
      order: 4,
      find: () => [
        { key: 'thread:a', title: 'the frost came early', run: open('a') },
        { key: 'thread:b', title: 'no frost this week', name: 'Seed order', run: open('b') },
      ],
    });
    const groups = await gather('frost', [byName, bySaid, tasks], [], ctx, new AbortController().signal);
    expect(groups.map((g) => [g.name, g.hits.map((h) => h.title)])).toEqual([
      ['Threads', ['Frost dates', 'no frost this week']],
      ['Tasks', ['Frost dates']],
    ]);
  });

  it('opens on what was used last, newest first, once each', async () => {
    setRecentHere('Tico Team\u0000human:chris', '');
    remember({ key: 'task:7', title: 'Frost dates', run: { id: 'task.open', input: { task: 7 } } });
    remember({ key: 'page:/settings', title: 'Settings', run: { id: 'shell.goTo', input: { to: '/settings' } } });
    remember({ key: 'task:7', title: 'Frost dates', run: { id: 'task.open', input: { task: 7 } } });
    expect(readRecent().map((h) => h.key)).toEqual(['task:7', 'page:/settings']);
    const groups = await gather('', [tasks], [goTo], ctx, new AbortController().signal);
    expect(groups.map((g) => g.name)).toEqual(['Recent']);
    // before the app knows who is signed in, nothing stored is shown, and nothing is kept
    setRecentHere('', '');
    expect(readRecent()).toEqual([]);
    remember({ key: 'page:/x', title: 'X', run: { id: 'shell.goTo', input: { to: '/x' } } });
    setRecentHere('Tico Team\u0000human:chris', '');
    expect(readRecent().map((h) => h.key)).toEqual(['task:7', 'page:/settings']);
    setRecentHere('', '');
  });

  it('drops a Recent row whose view the app learned is gone, by the view it opens: a doc by its library page', () => {
    setRecentHere('Tico Team\u0000human:chris', '');
    remember({ key: 'doc:d1', title: 'Pricing (private)', run: { id: 'docs.open', input: { doc: 'd1' } } });
    remember({ key: 'thread:th1', title: 'Launch', run: { id: 'threads.open', input: { thread: 'th1' } } });
    remember({ key: 'doc:d2', title: 'Roadmap', run: { id: 'docs.open', input: { doc: 'd2' } } });
    forgetView('page:/library/d1');
    forgetView('page:/threads/th1');
    expect(readRecent().map((h) => h.key)).toEqual(['doc:d2']);
    forgetRecentViews();
    setRecentHere('', '');
  });

  it('opens with nothing typed on Recent views, the open view left out, then its own Recent items not already there', async () => {
    const me = 'Tico Team\u0000human:chris';
    setRecentHere(me, '');
    noteView({ key: 'page:/tasks/product', to: '/tasks/product', trail: ['Tasks', 'Product'] });
    noteView({ key: 'task:7', to: '/tasks/product?task=7', trail: ['Tasks', 'Product', 'Frost dates'] });
    noteView({ key: 'page:/library/docs/d1', to: '/library/docs/d1', trail: ['Library', 'Docs', 'Release notes'] });
    setRecentHere(me, 'page:/library/docs/d1');
    remember({ key: 'page:/settings', title: 'Settings', run: { id: 'shell.goTo', input: { to: '/settings' } } });
    remember({ key: 'page:/tasks/product', title: 'Tasks, Product', run: { id: 'shell.goTo', input: { to: '/tasks/product' } } });
    remember({ key: 'task:7', title: 'Frost dates', run: { id: 'task.open', input: { task: 7 } } });
    const groups = await gather('', [tasks], [goTo], ctx, new AbortController().signal);
    expect(groups.map((g) => [g.name, g.hits.map((h) => h.title)])).toEqual([
      ['Recent views', ['Tasks › Product › Frost dates', 'Tasks › Product']],
      ['Recent', ['Settings']],
    ]);
    expect(groups[0]!.hits[0]!.run).toEqual({ id: 'shell.openView', input: { to: '/tasks/product?task=7' } });
    // a word replaces them with results
    expect((await gather('frost', [tasks], [], ctx, new AbortController().signal)).map((g) => g.name)).toEqual(['Tasks']);
    // signed in as someone else (or not yet known) on this device: none of that person's Recent
    forgetRecentViews();
    setRecentHere('Tico Team\u0000human:sam', '');
    expect(readRecent()).toEqual([]);
    setRecentHere(me, '');
    expect(readRecent().map((h) => h.key)).toEqual(['task:7', 'page:/tasks/product', 'page:/settings']);
    // a task the app learns this person can no longer read leaves it
    forgetTask(7);
    expect(readRecent().map((h) => h.key)).toEqual(['page:/tasks/product', 'page:/settings']);
    setRecentHere('', '');
  });

  it('leaves out of its own Recent only what opens a Recent views row: the same task or page, never a namesake', () => {
    const views = [
      { key: 'task:7', to: '/tasks/product?task=7', trail: ['Tasks', 'Product', 'Frost dates (renamed)'] },
      { key: 'page:/tasks/product', to: '/tasks/product?owner=bot%3Aqa', trail: ['Tasks', 'Product'] },
      { key: 'page:/threads/th1', to: '/threads/th1', trail: ['Threads', 'Launch'] },
      { key: 'page:/library/d2', to: '/library/d2', trail: ['Library', 'Pricing'] },
    ];
    const recent = [
      // the same task under its old name
      { key: 'task:7', title: 'Frost dates', run: { id: 'task.open', input: { task: 7, list: 'search:frost' } } },
      // another task that shares the new name
      { key: 'task:8', title: 'Frost dates (renamed)', run: { id: 'task.open', input: { task: 8 } } },
      { key: 'pipeline:product', title: 'Product', run: { id: 'tasks.open', input: { pipeline: 'product' } } },
      { key: 'thread:th1', title: 'Launch', run: { id: 'threads.open', input: { thread: 'th1' } } },
      { key: 'page:/tasks/product', title: 'Tasks, Product', run: { id: 'shell.goTo', input: { to: '/tasks/product' } } },
      { key: 'doc:d2', title: 'Pricing', run: { id: 'docs.open', input: { doc: 'd2' } } },
      // a doc that only shares a name with a thread in the list
      { key: 'doc:d1', title: 'Launch', run: { id: 'docs.open', input: { doc: 'd1' } } },
      // a goal opens a panel Search cannot place: kept
      { key: 'goal:g1', title: 'Pricing', run: { id: 'goals.open', input: { goal: 'g1' } } },
    ];
    expect(empty(views, recent).map((g) => [g.name, g.hits.map((h) => h.key)])).toEqual([
      ['Recent views', ['view:task:7', 'view:page:/tasks/product', 'view:page:/threads/th1', 'view:page:/library/d2']],
      ['Recent', ['task:8', 'doc:d1', 'goal:g1']],
    ]);
  });

  it('marks a Recent views row with the menu’s icon for where it opens, a clock where the menu has no mark for it', () => {
    const views = [
      { key: 'task:7', to: '/tasks/product?task=7', trail: ['Tasks', 'Product', 'Frost dates'] },
      { key: 'page:/threads/th1', to: '/threads/th1', trail: ['Threads', 'Launch'] },
      { key: 'page:/library/d2', to: '/library/d2', trail: ['Library', 'Pricing'] },
      { key: 'page:/company/routines', to: '/company/routines?q=x', trail: ['Automations', 'Routines'] },
      { key: 'page:/inbox', to: '/inbox', trail: ['Inbox'] },
      { key: 'page:/settings/people', to: '/settings/people', trail: ['Settings', 'People'] },
      { key: 'page:/updates', to: '/updates', trail: ['Updates'] },
      { key: 'page:/team/qa', to: '/team/qa', trail: ['QA Owner'] },
      // an address the URL parser throws on can be stored (recentViews.test.ts): it still lists, with the clock
      { key: 'page:x', to: '//[', trail: ['Broken'] },
    ];
    expect(empty(views, [])[0]!.hits.map((h) => h.lead)).toEqual([
      { icon: 'tasks' },
      { icon: 'threads' },
      { icon: 'library' },
      { icon: 'orbit' },
      { icon: 'inbox' },
      { icon: 'gear' },
      { icon: 'updates' },
      { icon: 'clock' },
      { icon: 'clock' },
    ]);
  });

  describe('task rows', () => {
    const task = (n: number, title: string, more: Partial<SearchHit> = {}): SearchHit => ({
      key: `task:${n}`,
      title,
      name: `#${n}`,
      number: n,
      run: { id: 'task.open', input: { task: n } },
      ...more,
    });

    it('opens on Enter only for the whole title, its title without leading tags, its own name or its number', () => {
      const t = task(412, '(B) Fix login');
      for (const q of ['fix login', ' Fix  Login ', '(B) Fix login', '412', '#412']) expect(isExact(t, q)).toBe(true);
      for (const q of ['fix', 'login fix', '41', '#4120', '']) expect(isExact(t, q)).toBe(false);
      // the id its board shows, which the provider names the hit by
      expect(isExact(task(35001, 'Frost dates', { name: 'G35001' }), 'g35001')).toBe(true);
    });

    it('drops leading tags from tasks only: a file, a comment or a person keeps its whole name', () => {
      for (const key of ['file:f1', 'thread:t1', 'bot:b']) {
        const h: SearchHit = { key, title: '(B) Fix login', run: { id: 'shell.goTo', input: { to: '/x' } } };
        expect(isExact(h, 'fix login')).toBe(false);
        expect(isExact(h, '(b) fix login')).toBe(true);
        expect(shownTitle(h, 'login')).toEqual({ title: '(B) Fix login' });
      }
    });

    it('shows a leading tag and the number only when they are what was searched for', () => {
      const t = task(412, '(B) Fix login');
      expect(shownTitle(t, 'login')).toEqual({ title: 'Fix login' });
      expect(shownTitle(t, 'b')).toEqual({ title: '(B) Fix login' });
      expect(shownTitle(t, '(B) login')).toEqual({ title: '(B) Fix login' });
      expect(shownTitle(t, '#412')).toEqual({ title: 'Fix login', number: '#412' });
      expect(shownTitle(t, '412')).toEqual({ title: 'Fix login', number: '#412' });
      // a word in both the tag and the title is the title's
      expect(shownTitle(task(9, '(LOG) Read the login log'), 'log')).toEqual({ title: 'Read the login log' });
    });

    it('names the titles two rows share, as shown, so only those rows say their pipeline', () => {
      const hits = [task(1, 'Plan review', { aside: 'General' }), task(2, '(B) Plan review', { aside: 'Dev' }), task(3, 'Ship it', { aside: 'Dev' })];
      expect([...sharedTitles(hits, 'plan')]).toEqual(['plan review']);
    });

    it('splits results into pills: People, Tasks, Comments and Files always, then the others; open tasks before finished ones', () => {
      const groups: Group[] = [
        { name: 'People', hits: [{ key: 'bot:qa', title: 'QA Owner', run: goTo as never }] },
        { name: 'Tasks', hits: [task(1, 'Done one', { ended: 'done' }), task(2, 'Open one'), task(3, 'Closed one', { ended: 'closed' }), task(4, 'Open two')] },
        { name: 'Settings', hits: [{ key: 'settings:x', title: 'X', run: goTo as never }] },
        { name: 'Threads', hits: [{ key: 'thread:a', title: 'A', run: goTo as never }] },
      ];
      const pills = pillsOf(groups);
      expect(pills.map((p) => [p.label, p.hits.length])).toEqual([
        ['People', 1],
        ['Tasks', 4],
        ['Comments', 1],
        ['Files', 0],
        ['Settings', 1],
      ]);
      expect(pills[1]!.hits.map((h) => h.title)).toEqual(['Open one', 'Open two', 'Done one', 'Closed one']);
    });

    it('lists every hit best first with its kind: a teammate found by name above a task, each kind in its own order, finished tasks last', () => {
      const mate = (key: string, title: string): SearchHit => ({ key, title, run: { id: 'shell.goTo', input: { to: `/team/${key}` } } });
      const groups: Group[] = [
        // a server's order is its ranking: kept within its group
        { name: 'Tasks', hits: [task(1, 'Ops review', { ended: 'done' }), task(2, 'Ops review notes'), task(3, 'Plan the ops offsite')] },
        // as gather orders them: the agent first
        { name: 'People', hits: [mate('bot:ops', 'Ops Lead'), mate('human:ops', 'Ops Lead')] },
        { name: 'Settings', hits: [{ key: 'settings:ops', title: 'Settings, Ops', name: 'Ops', run: goTo as never }] },
      ];
      const best = bestFirst(groups, 'ops');
      expect(best.map((b) => [b.hit.key, b.tag])).toEqual([
        ['settings:ops', 'Setting'],
        ['bot:ops', 'Agent'],
        ['human:ops', 'Person'],
        ['task:2', 'Task'],
        ['task:3', 'Task'],
        ['task:1', 'Task'],
      ]);
    });
  });

  describe('servers wait for a pause in the typing', () => {
    afterEach(() => vi.useRealTimers());
    const server = () => {
      const find = vi.fn(() => [{ key: 'task:9', title: 'Frost cloth', run: { id: 'task.open', input: { task: 9 } } }]);
      return { find, provider: defineSearch({ group: 'Server', order: 0, remote: true, find }) };
    };

    it('shows ready groups and starts the debounced search while a cold list is still loading', async () => {
      vi.useFakeTimers();
      const { find, provider } = server();
      let finishList!: () => void;
      const list = defineSearch({
        group: 'List',
        order: 2,
        find: () => new Promise((resolve) => { finishList = () => resolve([]); }),
      });
      const early: Group[][] = [];
      const done = gather('frost', [provider, tasks, list], [], ctx, new AbortController().signal, (g) => early.push(g));
      await vi.advanceTimersByTimeAsync(REMOTE_WAIT_MS - 1);
      expect(early.map((g) => g.map((x) => x.name))).toEqual([['Tasks']]);
      expect(find).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1);
      expect(find).toHaveBeenCalledTimes(1);
      expect(early.at(-1)?.map((g) => g.name)).toEqual(['Server', 'Tasks']);
      finishList();
      expect((await done).map((g) => g.name)).toEqual(['Server', 'Tasks']);
    });

    it('never asks the server for words typed over before the pause', async () => {
      vi.useFakeTimers();
      const { find, provider } = server();
      const typed = new AbortController();
      const done = gather('fro', [provider], [], ctx, typed.signal);
      await vi.advanceTimersByTimeAsync(REMOTE_WAIT_MS / 2);
      typed.abort();
      await vi.advanceTimersByTimeAsync(REMOTE_WAIT_MS);
      expect(await done).toEqual([]);
      expect(find).not.toHaveBeenCalled();
    });
  });
});
