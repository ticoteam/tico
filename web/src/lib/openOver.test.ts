import { createMemoryHistory, createRootRoute, createRoute, createRouter } from '@tanstack/react-router';
import { describe, expect, it, vi } from 'vitest';
import { hearListClicks, openTasksOver } from './openOver';
import { closeTask, FROM_LIST, FROM_NEEDS_YOU, openedFromList, openedFromNeedsYou, OVER_PAGE, type Steps } from './places';
import { changeWords, withOpen } from './taskAddress';

/** A router with a page, a board and a task's old addresses, opening tasks over the page as the app's does. */
async function at(href: string, oldTask?: (hash: string) => boolean) {
  const root = createRootRoute();
  const page = (path: string) => createRoute({ getParentRoute: () => root, path });
  const router = createRouter({
    routeTree: root.addChildren([page('/team/$who'), page('/tasks/$pipeline'), page('/task/$task'), page('/tasks/$pipeline/$task'), page('/tasks/$pipeline/$task/$tab')]),
    history: createMemoryHistory({ initialEntries: [href] }),
  });
  openTasksOver(router, oldTask);
  await router.load();
  return router;
}
const steps = (r: Awaited<ReturnType<typeof at>>) => r as unknown as Steps;

describe('a task opened from a page', () => {
  it("opens over the page it was opened on, the page's own words kept, and one Back closes it", async () => {
    const r = await at('/team/qa?tab=files');
    await r.navigate({ to: '/tasks/$pipeline/$task', params: { pipeline: 'eng', task: '7' } } as never);
    expect(r.state.location.pathname).toBe('/team/qa');
    expect(r.state.location.search).toEqual({ tab: 'files', task: 7 });
    expect((r.state.location.state as unknown as Record<string, unknown>)[OVER_PAGE]).toBe(true);
    // another task while one is open takes its place: still one step over the page
    await r.navigate({ href: '/tasks/eng/8/details?v=2' });
    expect(r.state.location.search).toEqual({ tab: 'files', task: 8, 'task.tab': 'details', 'task.v': 2 });
    closeTask(steps(r));
    await r.load(); // as the app's router does when the history moves
    expect(r.state.location.pathname).toBe('/team/qa');
    expect(r.state.location.search).toEqual({ tab: 'files' });
  });

  it('opened by its address alone (a cold link), closes to the page under it, with nothing to step back to', async () => {
    const r = await at('/tasks/eng?task=7&list=eng&view=list');
    closeTask(steps(r));
    await r.load(); // as the app's router does when the history moves
    expect(r.state.location.search).toEqual({ view: 'list' });
  });

  it('opened by a link to an anchored page, closes to that page at its anchor, never scrolled to it', async () => {
    const r = await at('/team/qa?task=7#notes');
    closeTask(steps(r));
    await r.load();
    expect(r.state.location.href).toBe('/team/qa#notes');
    expect((r.state.location.state as unknown as Record<string, unknown>).__hashScrollIntoViewOptions).toBe(false);
  });

  it('opened from a search hit over an anchored page: the page is not scrolled back to its anchor', async () => {
    const r = await at('/team/qa#notes');
    await r.navigate({ to: '.', search: ((s: Record<string, unknown>) => withOpen(s, { task: '7', list: 'search:frost' })) as never } as never);
    expect(r.state.location.href).toBe('/team/qa?task=7&list=search%3Afrost#notes');
    expect((r.state.location.state as unknown as Record<string, unknown>).__hashScrollIntoViewOptions).toBe(false);
  });

  it('keeps a link’s message (`#msg-<id>`) as the task opens over the page, and drops it when another task takes its place', async () => {
    const r = await at('/team/qa#notes');
    await r.navigate({ href: '/tasks/eng/7#msg-m42' });
    expect(r.state.location.pathname).toBe('/team/qa');
    expect(r.state.location.hash).toBe('msg-m42');
    // a link to a task with no message leaves the earlier task's message link behind
    await r.navigate({ href: '/tasks/eng/8' });
    expect(r.state.location.search).toMatchObject({ task: 8 });
    expect(r.state.location.hash).toBe('');
    // the page's own anchor is kept as ever
    const p = await at('/team/qa#notes');
    await p.navigate({ href: '/tasks/eng/7' });
    expect(p.state.location.hash).toBe('notes');
  });

  it('drops an old app address naming a task (`#/task/7`) that opened it over the page; a `#/notes` anchor stays', async () => {
    const oldTask = (hash: string) => /^#\/task\//.test(hash);
    const r = await at('/team/qa#/task/7', oldTask);
    await r.navigate({ href: '/task/7' });
    expect(r.state.location.pathname).toBe('/team/qa');
    expect(r.state.location.search).toMatchObject({ task: 7 });
    expect(r.state.location.hash).toBe('');
    const p = await at('/team/qa#/notes', oldTask);
    await p.navigate({ href: '/task/7' });
    expect(p.state.location.search).toMatchObject({ task: 7 });
    expect(p.state.location.hash).toBe('/notes');
  });

  it('drops an open task’s message link when the next task opens by its words on the page', async () => {
    const r = await at('/team/qa?task=7#msg-m42');
    await r.navigate({ to: '.', search: ((s: Record<string, unknown>) => withOpen(s, { task: '8' })) as never } as never);
    expect(r.state.location.search).toMatchObject({ task: 8 });
    expect(r.state.location.hash).toBe('');
  });

  it('takes its list from the list the press was in, and keeps it moving between tasks', async () => {
    hearListClicks(document);
    const r = await at('/tasks/eng');
    const list = document.createElement('div');
    list.dataset.list = 'eng';
    const row = document.createElement('a');
    let went: Promise<void> | undefined;
    row.addEventListener('click', () => (went = r.navigate({ to: '/tasks/$pipeline/$task', params: { pipeline: 'eng', task: '7' } } as never)));
    list.append(row);
    document.body.append(list);
    row.click();
    await went;
    expect(r.state.location.search).toEqual({ task: 7, list: 'eng' });
    await r.navigate({ to: '/task/$task', params: { task: '9' } } as never);
    expect(r.state.location.search).toEqual({ task: 9, list: 'eng' });
    list.remove();
  });

  it('marks a task opened from Needs you: kept on its own tabs and the next row an answer opens, never on a task linked from it', async () => {
    hearListClicks(document);
    const r = await at('/tasks/eng');
    const list = document.createElement('div');
    list.dataset.list = '';
    const row = document.createElement('a');
    let went: Promise<void> | undefined;
    row.addEventListener('click', () => (went = r.navigate({ to: '/task/$task', params: { task: '7' } } as never)));
    list.append(row);
    document.body.append(list);
    row.click();
    await went;
    list.remove();
    expect(openedFromNeedsYou(steps(r))).toBe(true);
    expect(openedFromList(steps(r))).toBe(true);
    // its own tab, by its old address or by its words
    await r.navigate({ to: '/tasks/$pipeline/$task/$tab', params: { pipeline: 'eng', task: '7', tab: 'details' } } as never);
    expect(openedFromNeedsYou(steps(r))).toBe(true);
    expect(openedFromList(steps(r))).toBe(true);
    await r.navigate({ to: '.', search: changeWords((w) => ({ ...w, tab: 'spec' })) as never } as never);
    expect(openedFromNeedsYou(steps(r))).toBe(true);
    expect(openedFromList(steps(r))).toBe(true);
    // the next row, as an answer opens it
    await r.navigate({ to: '/task/$task', params: { task: '8' }, state: { [FROM_LIST]: true, [FROM_NEEDS_YOU]: true } } as never);
    expect(r.state.location.search).toEqual({ task: 8 });
    expect(openedFromNeedsYou(steps(r))).toBe(true);
    expect(openedFromList(steps(r))).toBe(true);
    // a related task's link on it
    await r.navigate({ href: '/task/9' });
    expect(r.state.location.search).toEqual({ task: 9 });
    expect(openedFromNeedsYou(steps(r))).toBe(false);
    expect(openedFromList(steps(r))).toBe(false);
  });

  it('marks a task opened from any list (board, teammate, search hit): kept on tabs and next-row steps, cleared on a related or standalone link', async () => {
    hearListClicks(document);
    // pipeline board list
    const r = await at('/tasks/eng?owner=bot%3Alo');
    const board = document.createElement('div');
    board.dataset.list = 'eng';
    const card = document.createElement('a');
    let went: Promise<void> | undefined;
    card.addEventListener('click', () => (went = r.navigate({ to: '/tasks/$pipeline/$task', params: { pipeline: 'eng', task: '7' } } as never)));
    board.append(card);
    document.body.append(board);
    card.click();
    await went;
    board.remove();
    expect(r.state.location.search).toEqual({ owner: 'bot:lo', task: 7, list: 'eng' });
    expect(openedFromList(steps(r))).toBe(true);
    expect(openedFromNeedsYou(steps(r))).toBe(false);
    // its own tab or words keep FROM_LIST and the pipeline list
    await r.navigate({ to: '/tasks/$pipeline/$task/$tab', params: { pipeline: 'eng', task: '7', tab: 'qa-report' } } as never);
    expect(openedFromList(steps(r))).toBe(true);
    await r.navigate({ to: '.', search: changeWords((w) => ({ ...w, ask: 'r1' })) as never } as never);
    expect(openedFromList(steps(r))).toBe(true);
    // stepping onward to the next row keeps list, board filters, OVER_PAGE and FROM_LIST in place
    const opened = r.history.length;
    await r.navigate({ to: '/task/$task', params: { task: '8' }, state: { [FROM_LIST]: true } } as never);
    expect(r.state.location.search).toEqual({ owner: 'bot:lo', task: 8, list: 'eng' });
    expect(openedFromList(steps(r))).toBe(true);
    expect(openedFromNeedsYou(steps(r))).toBe(false);
    expect((r.state.location.state as unknown as Record<string, unknown>)[OVER_PAGE]).toBe(true);
    expect(r.history.length).toBe(opened);
    // a related task's link on it clears FROM_LIST
    await r.navigate({ href: '/tasks/eng/9' });
    expect(r.state.location.search).toEqual({ owner: 'bot:lo', task: 9, list: 'eng' });
    expect(openedFromList(steps(r))).toBe(false);
    // a teammate's list
    const team = document.createElement('div');
    team.dataset.list = 'bot:qa';
    const row = document.createElement('a');
    row.addEventListener('click', () => (went = r.navigate({ to: '/task/$task', params: { task: '10' } } as never)));
    team.append(row);
    document.body.append(team);
    row.click();
    await went;
    team.remove();
    expect(r.state.location.search).toEqual({ owner: 'bot:lo', task: 10, list: 'bot:qa' });
    expect(openedFromList(steps(r))).toBe(true);
    // a search hit
    const s = await at('/team/qa');
    await s.navigate({ to: '.', search: ((p: Record<string, unknown>) => withOpen(p, { task: '7', list: 'search:frost' })) as never } as never);
    expect(openedFromList(steps(s))).toBe(true);
    expect(openedFromNeedsYou(steps(s))).toBe(false);
    // a standalone link (not in any list)
    const link = await at('/team/qa');
    await link.navigate({ href: '/tasks/eng/7' });
    expect(openedFromList(steps(link))).toBe(false);
  });

  it("hands the task's own words to a search update written for its old address, its tab in its path", async () => {
    const r = await at('/team/qa?task=12&task.tab=spec&task.ask=r1');
    await r.navigate({ to: '/tasks/$pipeline/$task/$tab', params: { pipeline: 'eng', task: '12', tab: 'spec' }, search: (prev: Record<string, unknown>) => ({ ...prev, v: 3 }) } as never);
    expect(r.state.location.search).toEqual({ task: 12, 'task.tab': 'spec', 'task.ask': 'r1', 'task.v': 3 });
  });

  it("keeps the step's mark and the page's hash as the open task's words change, so Close still steps back", async () => {
    const r = await at('/team/qa#notes');
    await r.navigate({ to: '/tasks/$pipeline/$task/$tab', params: { pipeline: 'eng', task: '7', tab: 'details' }, search: { file: 'f1' } } as never);
    const opened = r.history.length;
    // a file closed in Details, the list switched: updates in place
    await r.navigate({ to: '.', search: changeWords(({ file: _, ...rest }) => rest) as never, replace: true } as never);
    await r.navigate({ to: '.', search: ((s: Record<string, unknown>) => ({ ...s, list: 'eng' })) as never, replace: true } as never);
    expect(r.state.location.search).toEqual({ task: 7, list: 'eng', 'task.tab': 'details' });
    expect(r.state.location.hash).toBe('notes');
    expect((r.state.location.state as unknown as Record<string, unknown>)[OVER_PAGE]).toBe(true);
    // the page under it is never scrolled to its anchor as the task opens or changes
    expect((r.state.location.state as unknown as Record<string, unknown>).__hashScrollIntoViewOptions).toBe(false);
    expect(r.history.length).toBe(opened);
    closeTask(steps(r));
    await r.load();
    expect(r.state.location.href).toBe('/team/qa#notes');
    r.history.forward();
    await r.load();
    expect(r.state.location.search).toEqual({ task: 7, list: 'eng', 'task.tab': 'details' });
  });

  it("a search hit opens over the page in one step, and another hit picked while it is open takes its place", async () => {
    const r = await at('/team/qa');
    const hit = (task: string) => r.navigate({ to: '.', search: ((s: Record<string, unknown>) => withOpen(s, { task, list: 'search:frost' })) as never } as never);
    await hit('7');
    const opened = r.history.length;
    await hit('8');
    expect(r.history.length).toBe(opened);
    expect(r.state.location.search).toEqual({ task: 8, list: 'search:frost' });
    closeTask(steps(r));
    await r.load();
    expect(r.state.location.href).toBe('/team/qa');
    expect(r.history.length).toBe(opened);
  });

  it('forgets the list a press was in once that click is done, even a click stopped on its way', async () => {
    hearListClicks(document);
    const r = await at('/tasks/eng');
    const list = document.createElement('div');
    list.dataset.list = 'eng';
    const stop = document.createElement('button');
    stop.addEventListener('click', (e) => e.stopPropagation());
    list.append(stop);
    document.body.append(list);
    stop.click();
    await new Promise((done) => setTimeout(done));
    await r.navigate({ to: '/task/$task', params: { task: '9' } } as never);
    expect(r.state.location.search).toEqual({ task: 9 });
    list.remove();
  });

  it('each click it hears forgets the last one’s list as it starts, never a later one’s', async () => {
    hearListClicks(document);
    const set = vi.spyOn(globalThis, 'setTimeout');
    const clear = vi.spyOn(globalThis, 'clearTimeout');
    const list = document.createElement('div');
    list.dataset.list = 'eng';
    document.body.append(list);
    list.click();
    const first = set.mock.results.at(-1)?.value;
    list.click();
    expect(clear).toHaveBeenCalledWith(first);
    set.mockRestore();
    clear.mockRestore();
    list.remove();
  });

  it('leaves every other address alone', async () => {
    const r = await at('/team/qa');
    await r.navigate({ to: '/tasks/$pipeline', params: { pipeline: 'eng' } } as never);
    expect(r.state.location.pathname).toBe('/tasks/eng');
  });
});
