import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Profiler, useState, type ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient, recordVisit } from '@/data';
import { changeWords, forgetPlaces, openOf, openTasksOver } from '@/lib';
import { PageTabs } from '@/pagekinds/_parts/PageTabs';
import type { TaskData } from './queries';
import { taskDetailQuery, taskRefQuery } from './queries';
import { loadTask } from './routing';
import { forgetRecentViews, noteView, readRecentViews, setRecentHere, useOpenTask } from '@/data/recentViews';
import { renderHook } from '@testing-library/react';
import { TaskModal } from './TaskModal';
import { TaskHead } from './TaskHead';
import { Inline } from './Fact';
import { Viewer } from '@/kit/Viewer';
import { run } from '@/actions';
import { answering } from './answered';

/* The task open over a page (plan: the task modal): Comments | Details on a phone, an old tab link's preview sheet, what Esc closes first, the keyboard on a
   phone, what it lets go once closed, and the page under it left alone. */

vi.mock('@/live/follow', () => ({ useFollow: vi.fn() }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('@/data', async (orig) => ({ ...(await orig<object>()), recordVisit: vi.fn() }));

type Reply = { status: number; body: unknown };
const ok = (body: unknown): Reply => ({ status: 200, body });
const task = (more: Partial<TaskData> = {}): TaskData =>
  ({
    id: 't1',
    number: 12,
    title: 'Ship the order',
    status: 'open',
    lane: 'open',
    pipeline_id: 'p1',
    pipeline: { id: 'p1', name: 'Ops' },
    stage_id: 's1',
    stage: { id: 's1', name: 'Pack' },
    owner_id: 'bot:a1',
    requester_id: 'human:me',
    labels: [],
    created_at: '2026-11-01T10:00:00Z',
    documents: [{ file_id: 'f1', name: 'Packing list', version: 1 }],
    to_leave: [],
    waits: [],
    links: [],
    runs: [],
    children: [],
    parent: null,
    can_comment: true,
    mover: true,
    ...more,
  }) as unknown as TaskData;

let shown = task();
/** The task read held back until `let go` is called, where a test says so. */
let held: Promise<void> | null = null;
/** The task was deleted elsewhere: its read is not found. */
let deleted = false;
/** The task read's `own_thread`; undefined leaves it out, as an older server does. */
let ownThread: boolean | undefined;
/** The thread's read (GET /api/v2/threads/{cid}) held back until `let go` is called, where a test says so. */
let roomHeld: Promise<void> | null = null;
/** Every URL read, in order. */
let reads: string[] = [];
const taskRead = /\/api\/v2\/tasks\/(%2312|t1)(\?|$)/;
function serve() {
  vi.stubGlobal('fetch', async (url: string) => {
    const u = String(url);
    reads.push(u);
    if (taskRead.test(u)) {
      if (deleted) return json({ status: 404, body: { error: { code: 'not_found', message: 'No such task' } } });
      if (held) await held;
      return json(ok({ task: shown, runs: [], children: [], comments: [], events: [], messages: [], has_more: false, can_comment: true, mover: true, own_thread: ownThread }));
    }
    if (/\/api\/v2\/threads\/[^/?]+$/.test(u)) {
      if (roomHeld) await roomHeld;
      return json(ok({ id: 'c1', task_id: 't1', members: [] }));
    }
    if (u.includes('/files')) return json(ok({ files: [] }));
    if (u.includes('/api/v2/pipelines')) return json(ok({ pipelines: [{ id: 'p1', name: 'Ops', stages: [{ id: 's1', name: 'Pack', side: false }] }] }));
    if (u.includes('/needs-you')) return json(ok({ items: [] }));
    if (u.includes('/timeline')) return json(ok({ messages: [], next_cursor: null, read_marks: {} }));
    if (u.includes('/api/v2/tasks?')) return json(ok({ tasks: [] }));
    return json(ok({}));
  });
}
const json = (r: Reply) => new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });

function show(at: string, page: ReactNode = null) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => undefined} />
        {page}
        <TaskModal />
      </>
    ),
  });
  const tree = root.addChildren([createRoute({ getParentRoute: () => root, path: '/tasks' })]);
  const router = createRouter({ routeTree: tree, history: createMemoryHistory({ initialEntries: [at] }) });
  openTasksOver(router);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}
const modal = () => document.querySelector<HTMLElement>('.tmd');
const open = (router: ReturnType<typeof show>) => openOf(router.state.location.search as Record<string, unknown>);
const esc = (target: Element) => fireEvent.keyDown(target, { key: 'Escape' });
/** The phone's tabs, once the modal is drawn (it loads lazily) and its task is read. */
async function tabsShown() {
  await waitFor(() => expect(modal()).toBeTruthy());
  return within(modal()!).findByRole('tablist', { name: 'Task' });
}

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  shown = task();
  held = null;
  deleted = false;
  ownThread = undefined;
  roomHeld = null;
  reads = [];
  serve();
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.mocked(recordVisit).mockClear();
  delete document.documentElement.dataset.layout;
  forgetPlaces();
});

describe('on a phone', () => {
  beforeEach(() => {
    document.documentElement.dataset.layout = 'cards';
  });

  it('opens on Comments with Comments | Details as its only tabs: none for its pages or files', async () => {
    show('/tasks?task=12');
    const tabs = await tabsShown();
    expect(within(tabs).getAllByRole('tab').map((x) => x.textContent)).toEqual(['Comments', 'Details']);
    expect(within(tabs).getByRole('tab', { name: 'Comments' }).getAttribute('aria-selected')).toBe('true');
    expect(within(modal()!).queryByRole('tab', { name: 'Packing list' })).toBeNull();
    expect(within(modal()!).queryByRole('link', { name: 'Packing list' })).toBeNull();
    expect(modal()!.dataset.pane).toBe('comments');
  });

  it('a tap on Details shows Details and names it in the address; a tap on Comments goes back', async () => {
    const router = show('/tasks?task=12');
    fireEvent.click(within(await tabsShown()).getByRole('tab', { name: 'Details' }));
    await waitFor(() => expect(modal()!.dataset.pane).toBe('details'));
    expect(open(router)?.words.tab).toBe('details');
    fireEvent.click(within(modal()!).getByRole('tab', { name: 'Comments' }));
    await waitFor(() => expect(modal()!.dataset.pane).toBe('comments'));
    expect(open(router)?.words.tab).toBeUndefined();
  });

  it('an old link to a page’s tab opens it in the preview sheet over Comments; closing it leaves Comments', async () => {
    const router = show('/tasks?task=12&task.tab=packing-list');
    const sheet = await screen.findByRole('dialog', { name: 'Packing list' });
    expect(modal()!.dataset.pane).toBe('comments');
    fireEvent.click(within(sheet).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(open(router)?.words.tab).toBeUndefined());
    expect(open(router)?.task).toBe('12');
  });

  it('a page opened from Details shows in the preview sheet, and closing it goes back to Details', async () => {
    const router = show('/tasks?task=12&task.tab=details');
    await waitFor(() => expect(modal()?.dataset.pane).toBe('details'));
    const files = await within(modal()!).findByRole('region', { name: 'Pages and files' });
    fireEvent.click(within(files).getByRole('button', { name: /Pages and files/ }));
    fireEvent.click(await within(files).findByRole('link', { name: /Packing list/ }));
    const sheet = await screen.findByRole('dialog', { name: 'Packing list' });
    fireEvent.click(within(sheet).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(open(router)?.words.tab).toBe('details'));
    await waitFor(() => expect(modal()!.dataset.pane).toBe('details'));
  });

  it('an old link to a tab the task no longer has lands on Comments, never a blank sheet', async () => {
    const router = show('/tasks?task=12&task.tab=gone&task.v=3');
    await waitFor(() => expect(open(router)?.words.tab).toBeUndefined());
    expect(open(router)?.words.v).toBeUndefined();
    expect(screen.queryByRole('dialog', { name: 'Preview' })).toBeNull();
    expect(modal()!.dataset.pane).toBe('comments');
  });

  it('a session opened from Details raises Comments, its session in the chat', async () => {
    const router = show('/tasks?task=12&task.tab=details');
    await waitFor(() => expect(modal()!.dataset.pane).toBe('details'));
    await act(() => router.navigate({ to: '.', search: changeWords((w) => ({ ...w, tab: 'chat', session: 'bot:a1' })) as never }));
    await waitFor(() => expect(modal()!.dataset.pane).toBe('comments'));
    expect(open(router)?.words.session).toBe('bot:a1');
  });

  it('a task that is gone says so in its column, before Comments or Details is chosen', async () => {
    deleted = true;
    show('/tasks?task=12');
    await waitFor(() => expect(modal()).toBeTruthy());
    expect(await within(modal()!).findByRole('heading', { name: 'This task is gone' })).toBeTruthy();
    expect(modal()!.hasAttribute('data-pane')).toBe(false);
  });

  it('rides the keyboard while something in it is typed in: its bottom kept above the keys', async () => {
    const vv = Object.assign(new EventTarget(), { height: 768, scale: 1, offsetTop: 0 });
    vi.stubGlobal('visualViewport', vv);
    show('/tasks?task=12');
    await tabsShown();
    // a field in it (the composer, a reply) typed in
    const box = document.createElement('textarea');
    modal()!.append(box);
    act(() => box.focus());
    // the keys come up: 300 of the window's 768 are under them
    vv.height = 468;
    await act(async () => {
      vv.dispatchEvent(new Event('resize'));
      await new Promise((r) => requestAnimationFrame(r));
    });
    // on its layer, which the toasts' Undo stands in too
    expect(modal()!.closest<HTMLElement>('.vw')!.style.getPropertyValue('--kb')).toBe('300px');
    // the title and the tabs fold into one line, so the message answered stays in sight
    const head = modal()!.querySelector('.th')!;
    expect(head.classList.contains('is-compact')).toBe(true);
    expect(within(head as HTMLElement).getAllByRole('tab')).toHaveLength(2);
  });

  it('follows the focus with the keys up: into a field of it, it rides them; out of it, it lets them go', async () => {
    const vv = Object.assign(new EventTarget(), { height: 468, scale: 1, offsetTop: 0 });
    vi.stubGlobal('visualViewport', vv);
    const outside = document.body.appendChild(document.createElement('input'));
    act(() => outside.focus());
    show('/tasks?task=12');
    await tabsShown();
    const layer = modal()!.closest<HTMLElement>('.vw')!;
    await act(() => new Promise((r) => requestAnimationFrame(r)));
    expect(layer.style.getPropertyValue('--kb')).toBe('0px');
    // the keys stay up as the focus moves in: nothing the window says changes
    const box = modal()!.appendChild(document.createElement('textarea'));
    act(() => box.focus());
    expect(layer.style.getPropertyValue('--kb')).toBe('300px');
    outside.remove();
  });
});

describe('on a computer', () => {
  it('heads both columns with the same crumb, ⋯ and ✕, and no tab row: Comments and Details side by side', async () => {
    show('/tasks?task=12');
    await waitFor(() => expect(modal()).toBeTruthy());
    const head = await waitFor(() => {
      const found = modal()!.querySelector<HTMLElement>('.tmd-panes .th');
      if (!found?.querySelector('.th-crumb')) throw new Error('no head yet');
      return found;
    });
    expect(within(head).getByRole('link', { name: 'Ops' }).getAttribute('href')).toBe('/tasks/p1');
    expect(within(head).getByRole('button', { name: 'Close' })).toBeTruthy();
    expect(within(head).queryByRole('tablist')).toBeNull();
    // the page under it draws no second crumb
    expect(modal()!.querySelectorAll('[data-target="task-stage:t1"]')).toHaveLength(1);
    fireEvent.click(within(head).getByRole('button', { name: 'Stage: Pack' }));
    expect(await screen.findByRole('dialog', { name: 'Ops' })).toBeTruthy();
  });
});

// Read with node's fs (tests load no CSS, not even ?raw), and web's types leave node out.
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import

describe('the layer’s bar over the task', () => {
  it.each([
    ['a computer', 'sheets'],
    ['a phone', 'cards'],
  ])('on %s: folded away on a computer (the dialog still named), its grip kept on a phone', async (_, layout) => {
    const style = document.createElement('style');
    style.textContent = ['../../kit/Viewer/Viewer.css', './modal.css'].map((f) => fs.readFileSync(new URL(f, here), 'utf8')).join('\n');
    document.head.append(style);
    document.documentElement.dataset.layout = layout;
    try {
      show('/tasks?task=12');
      await waitFor(() => expect(modal()).toBeTruthy());
      const layer = modal()!.closest<HTMLElement>('.vw')!;
      const bar = layer.querySelector<HTMLElement>(':scope>.vw-bar')!;
      expect(await screen.findByRole('dialog', { name: 'Ship the order' })).toBeTruthy();
      const folded = [getComputedStyle(bar).position, getComputedStyle(layer).rowGap, getComputedStyle(layer).gridTemplateRows];
      expect(folded).toEqual(layout === 'cards' ? ['relative', '0px', 'auto minmax(0px, 1fr)'] : ['absolute', '0px', 'minmax(0px, 1fr)']);
      // the chat's head is one compact row on a computer: its face the small one
      if (layout !== 'cards') await waitFor(() => expect(modal()!.querySelector('.tmd-chat>.side-head .av-22')).toBeTruthy());
    } finally {
      style.remove();
    }
  });
});

describe('the list pulled out', () => {
  it('puts what it covers out of reach, and Esc folds it back to what pulled it out', async () => {
    Object.defineProperty(window, 'innerWidth', { value: 900, configurable: true });
    show('/tasks?task=12');
    const sheet = await screen.findByRole('dialog', { name: 'Ship the order' });
    const pull = within(sheet).getByRole('button', { name: 'Show the list' });
    fireEvent.click(pull);
    const covered = [modal()!.querySelector('.tmd-chat')!, modal()!.querySelector('.tmd-task')!, pull];
    expect(covered.map((el) => el.hasAttribute('inert'))).toEqual([true, true, true]);
    esc(sheet);
    expect(modal()!.classList.contains('is-list-up')).toBe(false);
    expect(covered.map((el) => el.hasAttribute('inert'))).toEqual([false, false, false]);
    expect(document.activeElement).toBe(pull);
  });
});

describe('on a computer, the preview in place of Details', () => {
  // the Packing list waits on the person: its OK is open to them
  const asked = (more: Partial<TaskData> = {}) =>
    task({ to_leave: [{ requirement_id: 'r1', line: 'Packing list approved', met: false, may: ['ok', 'no'], approval: { document: 'Packing list', file_id: 'f1' } }], ...more } as Partial<TaskData>);
  const pane = () => screen.findByRole('region', { name: 'Packing list preview' });

  it('opens the page that waits on the person as the task is first read, beside Comments and in place: one Back still leaves the task', async () => {
    shown = asked();
    const router = show('/tasks?task=12');
    const entries = router.history.length;
    const view = await pane();
    // named by its ask too, as Review › opens it: the thing and its version hold while its answer settles
    expect(open(router)?.words).toEqual(expect.objectContaining({ tab: 'packing-list', ask: 'r1' }));
    expect(router.history.length).toBe(entries);
    // in Details' place, Comments still beside it: no layer over the task
    expect(modal()!.querySelector('.tmd-task')!.contains(view)).toBe(true);
    expect(modal()!.querySelector('.tmd-chat')).toBeTruthy();
    expect(screen.queryByRole('dialog', { name: 'Packing list' })).toBeNull();
    expect(within(view).getByRole('region', { name: 'The decision' })).toBeTruthy();
  });

  it('never opens an email’s OK by itself, nor an ask that arrives while the task is open', async () => {
    shown = task({ to_leave: [{ requirement_id: 'r2', line: 'Send it?', met: false, may: ['ok', 'no'], shows: ['email:s1'] }] } as Partial<TaskData>);
    const router = show('/tasks?task=12');
    expect(await screen.findByRole('heading', { name: /To leave/ })).toBeTruthy();
    // read: the first look is over, an ask arriving later leaves the pane on Details
    act(() => void queryClient.setQueryData(taskDetailQuery('t1').queryKey, (was) => was && { ...was, to_leave: asked().to_leave }));
    expect(await screen.findByText('Packing list approved')).toBeTruthy();
    await act(async () => {});
    expect(open(router)?.words.tab).toBeUndefined();
    expect(screen.queryByRole('region', { name: /preview$/ })).toBeNull();
  });

  it('Details and ✕ go back to Details and name it, so it does not open again', async () => {
    shown = asked();
    for (const back of ['Details', 'Close preview']) {
      const router = show('/tasks?task=12');
      const view = await pane();
      fireEvent.click(within(view).getByRole('button', { name: back }));
      await waitFor(() => expect(open(router)?.words.tab).toBe('details'));
      expect(screen.queryByRole('region', { name: 'Packing list preview' })).toBeNull();
      // Details again, and the address keeps it there through a reload
      expect(await screen.findByRole('button', { name: 'Add' })).toBeTruthy();
      cleanup();
      const again = show(router.state.location.href);
      await screen.findByRole('button', { name: 'Add' });
      expect(open(again)?.words.tab).toBe('details');
      expect(screen.queryByRole('region', { name: 'Packing list preview' })).toBeNull();
      cleanup();
    }
  });

  it('Esc goes back to Details first, then closes the task', async () => {
    shown = asked();
    const router = show('/tasks?task=12&task.tab=packing-list');
    esc(await pane());
    await waitFor(() => expect(open(router)?.words.tab).toBe('details'));
    expect(open(router)?.task).toBe('12');
    esc(document.body);
    await waitFor(() => expect(open(router)).toBeNull());
  });

  it('⤢ shows the same preview full screen: its one decision, and the note typed in it, kept through ⤢ and back', async () => {
    shown = asked();
    const router = show('/tasks?task=12&task.tab=packing-list');
    const view = await pane();
    const changes = within(view).getByRole('button', { name: 'Request changes' });
    await waitFor(() => expect((changes as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(changes);
    const field = within(view).getByRole('textbox', { name: 'What should change?' });
    fireEvent.change(field, { target: { value: 'Add the batteries' } });
    const note = () => (within(view).getByRole('textbox', { name: 'What should change?' }) as HTMLTextAreaElement).value;
    fireEvent.click(within(view).getByRole('button', { name: 'Full screen' }));
    // the same preview over the whole window, never drawn again
    expect(screen.getByRole('dialog', { name: 'Packing list' })).toBe(view);
    expect(screen.getAllByRole('region', { name: 'The decision' })).toHaveLength(1);
    expect(note()).toBe('Add the batteries');
    // what it covers is out of reach, so Tab stays in it
    const covered = () => ['.tmd-panes', '.tmd-list', '.tmd-chat', '.tmd-task'].map((c) => modal()!.querySelector(c)!.hasAttribute('inert'));
    expect(covered()).toEqual([true, true, true, false]);
    // its own Esc brings it back in place, not to Details nor closing the task
    esc(view);
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Packing list' })).toBeNull());
    expect(covered()).toEqual([false, false, false, false]);
    expect(await pane()).toBe(view);
    expect(note()).toBe('Add the batteries');
    expect(open(router)?.words.tab).toBe('packing-list');
    // and Esc from outside it, or Exit full screen
    fireEvent.click(within(view).getByRole('button', { name: 'Full screen' }));
    esc(document.body);
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Packing list' })).toBeNull());
    expect(open(router)?.words.tab).toBe('packing-list');
    fireEvent.click(within(view).getByRole('button', { name: 'Full screen' }));
    fireEvent.click(within(view).getByRole('button', { name: 'Exit full screen' }));
    expect(screen.queryByRole('dialog', { name: 'Packing list' })).toBeNull();
    expect(note()).toBe('Add the batteries');
  });

  it('Esc inside the page’s own frame goes back as Esc outside it does: full screen first, then Details', async () => {
    shown = asked();
    const router = show('/tasks?task=12&task.tab=packing-list');
    const view = await pane();
    const frame = view.appendChild(document.createElement('iframe'));
    const from = (source: Window | null) => act(() => void window.dispatchEvent(new MessageEvent('message', { data: { ticoVisualKey: 'Escape' }, source })));
    fireEvent.click(within(view).getByRole('button', { name: 'Full screen' }));
    // another window's Esc is not the preview's
    from(window);
    expect(screen.getByRole('dialog', { name: 'Packing list' })).toBe(view);
    from(frame.contentWindow);
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Packing list' })).toBeNull());
    expect(open(router)?.words.tab).toBe('packing-list');
    from(frame.contentWindow);
    await waitFor(() => expect(open(router)?.words.tab).toBe('details'));
    expect(open(router)?.task).toBe('12');
  });

  /** Opened before with `before` waiting, on Details as it was left; opened again with nothing named, `after` waiting
      now, its read held until the returned function lets it go. */
  async function reopened(before: TaskData, after: TaskData) {
    shown = before;
    show('/tasks?task=12&task.tab=details');
    await screen.findByRole('button', { name: 'Add' });
    cleanup();
    shown = after;
    let go = () => {};
    held = new Promise<void>((r) => (go = r));
    const router = show('/tasks?task=12');
    // the copy from before is drawn while the read made as it opens is on its way
    await screen.findByRole('button', { name: 'Add' });
    return { router, go: async () => (act(go), await waitFor(() => expect(queryClient.isFetching()).toBe(0))) };
  }

  it('reopened, it opens what waits as the task now is, never by the copy read before', async () => {
    const { router, go } = await reopened(task(), asked());
    expect(open(router)?.words.tab).toBeUndefined();
    await go();
    expect(await pane()).toBeTruthy();
    expect(open(router)?.words.ask).toBe('r1');
  });

  it('an answer started before the task is read as it opens leaves the rest to that answer: nothing opens by itself', async () => {
    const { router, go } = await reopened(asked(), asked());
    act(() => void answering('t1', 'r1'));
    await go();
    await act(async () => {});
    expect(open(router)?.words.tab).toBeUndefined();
    expect(screen.queryByRole('region', { name: /preview$/ })).toBeNull();
  });
});

describe('Esc', () => {
  it('folds the list pulled out over it first, leaves another layer’s and a field’s own Esc alone, then closes the task', async () => {
    Object.defineProperty(window, 'innerWidth', { value: 900, configurable: true });
    const router = show('/tasks?task=12');
    await waitFor(() => expect(modal()).toBeTruthy());
    const sheet = await screen.findByRole('dialog', { name: 'Ship the order' });
    // the list pulled out (a narrow window)
    fireEvent.click(within(sheet).getByRole('button', { name: 'Show the list' }));
    expect(modal()!.classList.contains('is-list-up')).toBe(true);
    esc(sheet);
    expect(modal()!.classList.contains('is-list-up')).toBe(false);
    expect(open(router)?.task).toBe('12');
    // Cmd+K's search, a dialog of its own in its layer: its Esc is its own
    const search = document.createElement('div');
    search.setAttribute('role', 'dialog');
    sheet.append(search);
    esc(search.appendChild(document.createElement('input')));
    search.remove();
    expect(open(router)?.task).toBe('12');
    // a field that keeps its Esc (a title being edited)
    const title = document.createElement('input');
    title.addEventListener('keydown', (e) => e.preventDefault());
    sheet.append(title);
    esc(title);
    title.remove();
    expect(open(router)?.task).toBe('12');
    // nothing has the focus (a link opened cold, a file closed over it): the task's
    esc(document.body);
    await waitFor(() => expect(open(router)).toBeNull());
  });
});

describe('closed', () => {
  it('lets the last task go once it has faded: nothing drawn, nothing read for it', async () => {
    const router = show('/tasks?task=12');
    await screen.findByRole('dialog', { name: 'Ship the order' });
    await act(() => router.navigate({ to: '.', search: {} as never }));
    await waitFor(() => expect(modal()).toBeNull());
    expect(queryClient.getQueryCache().find({ queryKey: taskRefQuery('12').queryKey })?.getObserversCount() ?? 0).toBe(0);
  });

  it('goes to the person’s page history once each time a task opens, not again as its tabs change', async () => {
    const router = show('/tasks?task=12');
    await screen.findByRole('dialog', { name: 'Ship the order' });
    await act(() => router.navigate({ to: '.', search: changeWords((w) => ({ ...w, tab: 'details' })) as never }));
    await act(() => new Promise((r) => setTimeout(r, 450)));
    await act(() => router.navigate({ to: '.', search: changeWords((w) => ({ ...w, tab: 'packing-list' })) as never }));
    await act(() => new Promise((r) => setTimeout(r, 450)));
    expect(vi.mocked(recordVisit).mock.calls).toEqual([['/task/12', 'Ship the order']]);
  });
});

describe('Recent views', () => {
  const ME = 'Fernhill\u0000human:me';
  afterEach(() => {
    forgetRecentViews();
    setRecentHere('', '');
  });

  it('names the task by its number, whether its address used the number or the id', async () => {
    const hook = renderHook(() => useOpenTask('t1'));
    show('/tasks?task=t1');
    await screen.findByRole('dialog', { name: 'Ship the order' });
    await waitFor(() => expect(hook.result.current).toEqual(expect.objectContaining({ name: 'Ship the order', as: '12' })));
  });

  it('drops a task deleted elsewhere when its page finds it gone, though its address was read before in this tab', async () => {
    setRecentHere(ME, '');
    noteView({ key: 'task:12', to: '/tasks?task=12', trail: ['Tasks', 'Ship the order'] });
    noteView({ key: 'page:/needs-you', to: '/needs-you', trail: ['Needs you'] });
    // read earlier in this tab: its address is known, and stays so
    queryClient.setQueryData(taskRefQuery('12').queryKey, 't1');
    deleted = true;
    show('/tasks?task=12');
    await waitFor(() => expect(readRecentViews(ME).map((r) => r.key)).toEqual(['page:/needs-you']));
  });
});

describe('the page under it', () => {
  it('its tab row draws nothing as a task opens over it, changes tab or goes on to the next', async () => {
    let draws = 0;
    const page = (
      <Profiler id="tabs" onRender={() => void draws++}>
        <PageTabs label="Ops" tabs={[{ label: 'Board', to: '/tasks' }, { label: 'List', to: '/tasks', search: { view: 'list' } }]} />
      </Profiler>
    );
    const router = show('/tasks', page);
    await screen.findByRole('navigation', { name: 'Ops' });
    const before = draws;
    await act(() => router.navigate({ to: '.', search: { task: 12, list: 'p1' } as never }));
    await screen.findByRole('dialog', { name: 'Ship the order' });
    await act(() => router.navigate({ to: '.', search: changeWords((w) => ({ ...w, tab: 'details' })) as never }));
    await act(() => router.navigate({ to: '.', search: { task: 13, list: 'p1' } as never }));
    expect(draws - before).toBe(0);
    cleanup();
  });
});

describe('narrow-to-wide drawer lockout (T1)', () => {
  it('clears inert and resets drawer state when widening past 1100px with list open', async () => {
    const listeners = new Set<() => void>();
    const mq = {
      matches: true,
      media: '(width < 1100px)',
      addEventListener: (_: string, fn: () => void) => listeners.add(fn),
      removeEventListener: (_: string, fn: () => void) => listeners.delete(fn),
    };
    vi.stubGlobal('matchMedia', () => mq);
    Object.defineProperty(window, 'innerWidth', { value: 900, configurable: true });
    show('/tasks?task=12');
    const sheet = await screen.findByRole('dialog', { name: 'Ship the order' });
    const pull = within(sheet).getByRole('button', { name: 'Show the list' });
    fireEvent.click(pull);
    expect(modal()!.classList.contains('is-list-up')).toBe(true);
    expect(modal()!.querySelector('.tmd-chat')!.hasAttribute('inert')).toBe(true);
    expect(modal()!.querySelector('.tmd-task')!.hasAttribute('inert')).toBe(true);

    // Widen past 1100px
    act(() => {
      mq.matches = false;
      Object.defineProperty(window, 'innerWidth', { value: 1280, configurable: true });
      listeners.forEach((fn) => fn());
      window.dispatchEvent(new Event('resize'));
    });
    expect(modal()!.classList.contains('is-list-up')).toBe(false);
    expect(modal()!.querySelector('.tmd-chat')!.hasAttribute('inert')).toBe(false);
    expect(modal()!.querySelector('.tmd-task')!.hasAttribute('inert')).toBe(false);
    expect(modal()!.querySelector('.tmd-panes')!.hasAttribute('inert')).toBe(false);

    // Narrowing again must NOT pop the drawer back open
    act(() => {
      mq.matches = true;
      Object.defineProperty(window, 'innerWidth', { value: 900, configurable: true });
      listeners.forEach((fn) => fn());
      window.dispatchEvent(new Event('resize'));
    });
    expect(modal()!.classList.contains('is-list-up')).toBe(false);
    expect(modal()!.querySelector('.tmd-chat')!.hasAttribute('inert')).toBe(false);
  });
});

describe('Inline Escape inside Viewer (O2)', () => {
  it('cancels inline edit on Escape without closing the surrounding Viewer/TaskModal', async () => {
    const onClose = vi.fn();
    const onEnd = vi.fn();
    render(
      <Viewer open onClose={(esc) => !esc?.defaultPrevented && onClose()} title="Ship the order">
        <Inline label="Estimate" initial="2d" onSave={async () => null} onEnd={onEnd} />
      </Viewer>,
    );
    const input = await screen.findByRole('textbox', { name: 'Estimate' });
    fireEvent.keyDown(input, { key: 'Escape' });
    expect(onEnd).toHaveBeenCalledTimes(1);
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe('TaskHead task switching resets local state (T2)', () => {
  it('resets Title rename state and MoreMenu delete dialog when switching cached tasks', async () => {
    const t1 = task({ id: 't1', number: 12, title: 'Task Alpha' });
    const t2 = task({ id: 't2', number: 13, title: 'Task Beta' });
    let cur = t1;
    let redraw!: () => void;
    const Host = () => {
      const [, bump] = useState(0);
      redraw = () => bump((n) => n + 1);
      return <TaskHead t={cur} view="comments" onView={() => {}} onClose={() => {}} tabs={false} />;
    };
    const root = createRootRoute({ component: Host });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    // Start renaming Task Alpha
    fireEvent.click(await screen.findByRole('heading', { name: 'Task Alpha' }));
    const titleInput = screen.getByRole('textbox', { name: 'Title' }) as HTMLInputElement;
    fireEvent.change(titleInput, { target: { value: 'Edited Alpha' } });

    // Open Delete dialog on Task Alpha
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    expect(await screen.findByRole('alertdialog', { name: /Delete “Task Alpha”/ })).toBeTruthy();

    // Switch to cached Task Beta
    act(() => {
      cur = t2;
      redraw();
    });
    expect(screen.queryByRole('textbox', { name: 'Title' })).toBeNull();
    expect(screen.getByRole('heading', { name: 'Task Beta' })).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    void run;
  });
});

describe('a click on a task', () => {
  it('reads the task once: the read that found its number is the one its page draws', async () => {
    show('/tasks?task=12');
    await screen.findByRole('dialog', { name: 'Ship the order' });
    await waitFor(() => expect(reads.some((u) => u.includes('/files'))).toBe(true));
    expect(reads.filter((u) => taskRead.test(u))).toEqual([expect.stringContaining('/api/v2/tasks/%2312?view=detail')]);
  });

  it('a task read ahead (a hover) draws at once, and its page reads it again behind it', async () => {
    await loadTask(queryClient, '12', undefined, undefined, { ahead: true });
    reads = [];
    let letGo = () => {};
    held = new Promise((done) => (letGo = done));
    show('/tasks?task=12');
    // drawn from the read ahead while the page's own read is still out
    await screen.findByRole('dialog', { name: 'Ship the order' });
    await waitFor(() => expect(reads.filter((u) => taskRead.test(u))).toEqual([expect.stringContaining('/api/v2/tasks/t1?view=detail')]));
    letGo();
  });

  it('reads its chat beside the thread, when the task read says the thread is its own', async () => {
    shown = task({ conversation_id: 'c1' });
    ownThread = true;
    let letGo = () => {};
    roomHeld = new Promise((done) => (letGo = done));
    show('/tasks?task=12');
    // the timeline is asked for while the thread's own read is still out
    await waitFor(() => expect(reads.some((u) => u.includes('/api/v2/threads/c1/timeline'))).toBe(true));
    expect(reads.some((u) => u.endsWith('/api/v2/threads/c1'))).toBe(true);
    letGo();
  });

  it('waits for the thread when the task read does not say (an older server)', async () => {
    shown = task({ conversation_id: 'c1' });
    let letGo = () => {};
    roomHeld = new Promise((done) => (letGo = done));
    show('/tasks?task=12');
    await waitFor(() => expect(reads.some((u) => u.endsWith('/api/v2/threads/c1')) && reads.some((u) => u.includes('/files'))).toBe(true));
    expect(reads.some((u) => u.includes('/timeline'))).toBe(false);
    letGo();
    await waitFor(() => expect(reads.some((u) => u.includes('/api/v2/threads/c1/timeline'))).toBe(true));
  });
});
