// The app's boot order: every action registered before a page imports its feature's actions (a cycle otherwise).
import '@/actions';
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider, type AnyRouter } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { directoryQuery, queryClient, type Actor } from '@/data';
// eslint-disable-next-line no-restricted-imports -- the test hands the page a stream event, as the shell's startLive does
import { dispatch, installPatchers, resetPatchState } from '@/live/patch';
import { needed } from './LastRun';
import { fileName, fileOpen } from './model';
import { agentsQuery, groupsQuery, openTasksQuery, type AgentFile, type AgentRow, type Group, type LastStop } from './queries';
import { TeamWho } from './TeamWho';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('@/live/follow', () => ({ useFollow: vi.fn() }));

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

type Reply = { status: number; body: unknown };
let sent: { url: string; method: string; body: unknown }[] = [];
let reads: string[] = [];
function serve(reply: (url: string, method: string) => Reply | undefined) {
  sent = [];
  reads = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = String(url);
    const method = init?.method ?? 'GET';
    if (method === 'GET') reads.push(u);
    else sent.push({ url: u, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const r = reply(u, method) ?? fallback(u);
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}
const ok = (body: unknown = {}): Reply => ({ status: 200, body });
const fallback = (url: string): Reply => {
  if (url.includes('/api/v2/groups')) return { status: 200, body: groups };
  if (url.includes('/api/employees')) return { status: 200, body: roster };
  if (url.includes('/api/runs')) return { status: 200, body: [] };
  if (url.includes('/api/v2/tasks')) return { status: 200, body: { tasks: [] } };
  return { status: 200, body: {} };
};

let router: AnyRouter;
async function show(node: ReactNode, at: string) {
  // Her open tasks, read before the page draws: the page waits on them, and React holds back what shows once a wait
  // ends for 300ms after its fallback.
  await queryClient.prefetchQuery(openTasksQuery(ana.id));
  const root = createRootRoute({ component: () => node });
  router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

const ana: Actor = { id: 'bot:0190-ana', kind: 'agent', name: 'Ana', slug: 'ana' };
const pat: Actor = { id: 'human:p1', kind: 'person', name: 'Pat Doe' };
const actors = [ana, pat];
const byId = Object.fromEntries(actors.flatMap((a) => [[a.id, a], [a.slug ?? a.id.slice(6), a]]));
const groups: Group[] = [{ id: 'g1', name: 'Design', parent: '', lead: 'human:p1', bots: ['0190-ana'], bot_slugs: ['ana'], people: ['p1'], order: 0 }];
const roster: AgentRow[] = [{ id: '0190-ana', slug: 'ana', display_name: 'Ana', revision: 3 } as AgentRow];

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:p1', email: '', role: 'person', slug: null });
  queryClient.setQueryData(directoryQuery.queryKey, { actors, byId });
  queryClient.setQueryData(groupsQuery.queryKey, groups);
  queryClient.setQueryData(agentsQuery.queryKey, roster);
});
afterEach(() => vi.unstubAllGlobals());

const file = (over: Partial<AgentFile>): AgentFile =>
  ({
    id: 'f1',
    bot: '0190-ana',
    kind: 'document',
    library_kind: 'document',
    locator: 'stored',
    title: 'notes/plan.md',
    name: 'plan.md',
    open: { type: 'tico', url: '/api/v2/files/f1' },
    last_activity_at: '2026-11-18T10:00:00Z',
    scope: 'bot',
    state: 'ok',
    synced: true,
    version: 1,
    working: false,
    ...over,
  }) as AgentFile;

describe('Files @s614', () => {
  it('names a stored file by its own name and opens it over the page; a link opens at its provider over https', () => {
    expect(fileName(file({}))).toBe('plan.md');
    expect(fileOpen(file({}))).toEqual({ href: '/api/v2/files/f1', view: true });
    expect(fileOpen(file({ locator: 'remote_link', open: { type: 'external', url: 'https://example.com/a' } }))).toEqual({ href: 'https://example.com/a', view: false });
    expect(fileOpen(file({ locator: 'remote_link', open: { type: 'external', url: 'https://docs.google.com/d/1' } }))?.view).toBe(true);
    expect(fileOpen(file({ locator: 'remote_link', open: { type: 'external', url: 'http://example.com/a' } }))).toBeNull();
    expect(fileOpen(file({ open: null }))).toBeNull();
  });

  it('shows no Made recently section when it has none', async () => {
    serve((url) => (url.includes('/bots/ana/files') ? { status: 200, body: { bot: '0190-ana', files: [], total: 0, has_more: false, next_cursor: null, can_manage: true } } : undefined));
    await show(<TeamWho who="ana" />, '/team/ana');
    await waitFor(() => expect(queryClient.getQueryData(['team', 'files', 'ana'])).toBeTruthy());
    expect(await screen.findByRole('heading', { name: 'Nothing yet' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Made recently' })).toBeNull();
  });

  it('shows the three newest, then all of them; a plain click opens a stored file over the page', async () => {
    const files = ['a', 'b', 'c', 'd', 'e'].map((x, i) => file({ id: `f${i}`, title: `${x}.md`, name: `${x}.md`, open: { type: 'tico', url: `/api/v2/files/f${i}` } }));
    files[4] = file({ id: 'f4', locator: 'remote_link', title: 'Brief', name: null, open: { type: 'external', url: 'https://example.com/brief' } });
    serve((url) => (url.includes('/bots/ana/files') ? { status: 200, body: { bot: '0190-ana', files, total: 5, has_more: false, next_cursor: null, can_manage: true } } : undefined));
    await show(<TeamWho who="ana" />, '/team/ana');
    const section = await screen.findByRole('region', { name: 'Made recently' });
    expect(section.querySelectorAll('.row')).toHaveLength(3);
    const first = within(section).getByTitle('a.md');
    expect(first.getAttribute('href')).toBe('/api/v2/files/f0');
    expect(fireEvent.click(first)).toBe(false);
    expect(fireEvent.click(first, { metaKey: true })).toBe(true);
    fireEvent.click(within(section).getByRole('button', { name: '2 more' }));
    expect(section.querySelectorAll('.row')).toHaveLength(5);
    const link = within(section).getByTitle('Brief');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(fireEvent.click(link)).toBe(true);
    fireEvent.click(within(section).getByRole('button', { name: 'Less' }));
    expect(section.querySelectorAll('.row')).toHaveLength(3);
  });

  it('shows its newest pictures and videos first, each a click from its task, the rest behind All files', async () => {
    const notes = file({ id: 'f1', title: 'plan.md' });
    const still = file({ id: 'i1', kind: 'image', title: 'Frame 2', name: 'frame-2.png', version: 3, thumb_blob_id: 'b1', task_id: 't7', task_title: 'Beach clean' });
    const cut = file({ id: 'v1', kind: 'video', title: 'Host intro', name: 'intro.mp4', version: 1, poster_blob_id: 'b2', task_id: 't7', task_title: 'Beach clean' });
    serve((url) => {
      if (!url.includes('/bots/ana/files')) return undefined;
      const media = url.includes('media=true');
      const list = media ? [cut, still] : [notes, cut, still];
      // Made recently is not counted
      return ok({ bot: '0190-ana', files: list, total: media ? null : list.length, has_more: false, next_cursor: null });
    });
    await show(<TeamWho who="ana" />, '/team/ana');
    const section = await screen.findByRole('region', { name: 'Made recently' });
    const tiles = within(await within(section).findByRole('list', { name: 'Pictures and videos' })).getAllByRole('button');
    expect(tiles.map((b) => [b.getAttribute('aria-label'), b.querySelector('img')?.getAttribute('src')])).toEqual([
      ['Host intro', '/api/v2/files/v1/poster?v=1'],
      ['Frame 2', '/api/v2/files/i1/thumb?v=3'],
    ]);
    // at most six, so each loads now, never deferred until scrolled to
    expect(tiles.every((b) => !b.querySelector('img')?.hasAttribute('loading'))).toBe(true);
    expect(within(section).getAllByRole('link', { name: 'Beach clean' }).map((a) => a.getAttribute('href'))).toEqual(['/task/t7', '/task/t7']);
    expect(section.querySelectorAll('.row')).toHaveLength(0);
    fireEvent.click(within(section).getByRole('button', { name: 'All files' }));
    expect(section.querySelectorAll('.row')).toHaveLength(3);
  });

  it('searches its files on the server', async () => {
    serve((url) => {
      if (!url.includes('/bots/ana/files')) return undefined;
      const list = url.includes('q=') ? [file({ id: 'f9', title: 'note-9.md', name: 'note-9.md' })] : ['a', 'b', 'c', 'd'].map((x, i) => file({ id: `f${i}`, title: `${x}.md`, name: `${x}.md` }));
      return ok({ bot: '0190-ana', files: list, total: list.length, has_more: false, next_cursor: null });
    });
    await show(<TeamWho who="ana" />, '/team/ana');
    const section = await screen.findByRole('region', { name: 'Made recently' });
    fireEvent.click(within(section).getByRole('button', { name: 'Search files' }));
    fireEvent.change(within(section).getByRole('textbox', { name: 'Search files' }), { target: { value: 'notes' } });
    expect(await within(section).findByTitle('note-9.md')).toBeTruthy();
    expect(reads.some((u) => u.includes('/bots/ana/files') && u.includes('q=notes'))).toBe(true);
  });

  it('draws its pictures and videos without waiting on its whole file list', async () => {
    const still = file({ id: 'i1', kind: 'image', title: 'Frame 2', name: 'frame-2.png', thumb_blob_id: 'b1', task_id: 't7', task_title: 'Beach clean' });
    const media = ok({ bot: '0190-ana', files: [still], total: null, has_more: false, next_cursor: null });
    // its whole list never answers
    vi.stubGlobal('fetch', (url: string, init?: RequestInit) => {
      const u = String(url);
      if (u.includes('/bots/ana/files') && !u.includes('media=true'))
        return new Promise((_, fail) => init?.signal?.addEventListener('abort', () => fail(new DOMException('aborted', 'AbortError'))));
      const r = u.includes('/bots/ana/files') ? media : fallback(u);
      return Promise.resolve(new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } }));
    });
    await show(<TeamWho who="ana" />, '/team/ana');
    const section = await screen.findByRole('region', { name: 'Made recently' });
    expect(within(within(section).getByRole('list', { name: 'Pictures and videos' })).getAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual(['Frame 2']);
    expect(queryClient.getQueryState(['team', 'files', 'ana'])?.status).toBe('pending');
  });

  it('shows its first picture as it is made, and drops the section when its last one goes', async () => {
    const still = file({ id: 'i1', kind: 'image', title: 'Frame 2', name: 'frame-2.png', thumb_blob_id: 'b1', task_id: 't7', task_title: 'Beach clean' });
    let now: AgentFile[] = [];
    serve((url) => (url.includes('/bots/ana/files') ? ok({ bot: '0190-ana', files: now, total: url.includes('media=true') ? null : now.length, has_more: false, next_cursor: null }) : undefined));
    installPatchers();
    resetPatchState();
    await show(<TeamWho who="ana" />, '/team/ana');
    expect(await screen.findByRole('heading', { name: 'Nothing yet' })).toBeTruthy();
    const changed = () => act(() => dispatch('tasks', [{ seq: 2, id: 't7', kind: 'files', kinds: ['files'] }]));
    now = [still];
    changed();
    const section = await screen.findByRole('region', { name: 'Made recently' });
    expect(await within(section).findByRole('button', { name: 'Frame 2' })).toBeTruthy();
    // its whole list read again too: All files holds it
    fireEvent.click(within(section).getByRole('button', { name: 'All files' }));
    await waitFor(() => expect(section.querySelectorAll('.row')).toHaveLength(1));
    resetPatchState(); // past the gap between two reads of one key
    now = [];
    changed();
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Made recently' })).toBeNull());
  });
});

const stopped: LastStop = {
  kind: 'stopped',
  tone: 'alert',
  needs_person: true,
  action: 'review',
  at: '2026-11-18T10:00:00Z',
  reason: 'The run ended with an error before it finished.',
  text: 'Last run stopped partway.',
};

describe('Last run @s639', () => {
  it('says whether anything is needed in the old words', () => {
    expect(needed({ ...stopped, needs_person: false, tone: 'soft', action: null }, true)).toBe('No. Nothing was lost.');
    expect(needed(stopped, true)).toBe('Yes: say whether to try it again or let it go.');
    expect(needed(stopped, false)).toBe('Yes: a person who manages this agent decides whether to try it again.');
    expect(needed({ ...stopped, action: null }, true)).toBe('Yes, as the line above says.');
  });

  it('shows nothing when the last run finished', async () => {
    serve((url) => (url.includes('/api/v2/status?bot=ana') ? { status: 200, body: { bot: '0190-ana', status: { state: 'idle', last_stop: null } } } : undefined));
    await show(<TeamWho who="ana" />, '/team/ana');
    await waitFor(() => expect(queryClient.getQueryData(['team', 'status', 'ana'])).toBeNull());
    await screen.findByRole('heading', { name: 'Ana' });
    expect(screen.queryByText('Stopped')).toBeNull();
    expect(screen.queryByText('Last run')).toBeNull();
  });

  it('opens what happened from the Stopped pill, and Review opens the stopped run in Settings', async () => {
    serve((url) => (url.includes('/api/v2/status?bot=ana') ? { status: 200, body: { bot: '0190-ana', status: { state: 'crashed', last_stop: stopped } } } : undefined));
    await show(<TeamWho who="ana" />, '/team/ana');
    fireEvent.click(await screen.findByRole('button', { name: 'Stopped' }));
    const dialog = await screen.findByRole('dialog', { name: 'Last run' });
    expect(within(dialog).getByText('Last run stopped partway.')).toBeTruthy();
    expect(within(dialog).getByText('The run ended with an error before it finished.')).toBeTruthy();
    expect(within(dialog).getByText('Yes: say whether to try it again or let it go.')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Review' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/settings/agents'));
    expect(router.state.location.search).toEqual({ open: 'ana' });
  });

  it('a soft stop is a grey Last run with nothing to do', async () => {
    const soft: LastStop = { kind: 'never_started', tone: 'soft', needs_person: false, action: null, text: 'Last run didn’t start in time.' };
    serve((url) => (url.includes('/api/v2/status?bot=ana') ? { status: 200, body: { bot: '0190-ana', status: { state: 'idle', last_stop: soft } } } : undefined));
    await show(<TeamWho who="ana" />, '/team/ana');
    fireEvent.click(await screen.findByRole('button', { name: 'Last run' }));
    const dialog = await screen.findByRole('dialog', { name: 'Last run' });
    expect(within(dialog).getByText('No. Nothing was lost.')).toBeTruthy();
    expect(within(dialog).queryByRole('button', { name: 'Review' })).toBeNull();
  });

  it('opens from the head’s More too, where a narrow page hides the pill', async () => {
    const early = { tone: 'soft', needs_person: false, reason: 'It ran out of time', text: 'Stopped early' };
    serve((url) => (url.includes('/api/v2/status') ? ok({ status: { state: 'idle', last_stop: early } }) : undefined));
    await show(<TeamWho who="ana" />, '/team/ana');
    expect(await screen.findByRole('button', { name: /Last run/ })).toBeTruthy();
    fireEvent.click(screen.getAllByRole('button', { name: 'More' })[0]!);
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Last run' }));
    const dialog = await screen.findByRole('dialog', { name: 'Last run' });
    expect(within(dialog).getByText('Is anything needed?')).toBeTruthy();
    expect(within(dialog).getByText('No. Nothing was lost.')).toBeTruthy();
  });

  it('tells someone who does not manage the agent that a manager decides, with no Review', async () => {
    queryClient.setQueryData(agentsQuery.queryKey, [{ ...roster[0]!, can_manage: false }]);
    serve((url) => (url.includes('/api/v2/status?bot=ana') ? ok({ status: { state: 'crashed', last_stop: stopped } }) : undefined));
    await show(<TeamWho who="ana" />, '/team/ana');
    fireEvent.click(await screen.findByRole('button', { name: 'Stopped' }));
    const dialog = await screen.findByRole('dialog', { name: 'Last run' });
    expect(within(dialog).getByText('The run ended with an error before it finished.')).toBeTruthy();
    expect(within(dialog).getByText('Yes: a person who manages this agent decides whether to try it again.')).toBeTruthy();
    expect(within(dialog).queryByRole('button', { name: 'Review' })).toBeNull();
  });
});

describe('Assigned to others', () => {
  const task = (id: string, title: string) => ({ id, number: null, title, status: 'open', pipeline_id: null, owner_id: 'human:p2', updated_at: '2026-11-18T10:00:00Z' });
  const page = (count: number, tasks: ReturnType<typeof task>[], next: string | null) =>
    ok({ bot: '0190-ana', tabs: [{ key: 'others', name: 'Assigned to others', count, ids: tasks.map((t) => t.id), next }], tasks });

  it('shows what it asked others to do, not Nothing yet, when that is all it has', async () => {
    serve((url) => (url.includes('/bots/ana/task-tabs/tasks?tab=others') ? page(1, [task('t1', 'Book the venue')], null) : undefined));
    await show(<TeamWho who="ana" />, '/team/ana');
    const section = await screen.findByRole('region', { name: 'Assigned to others' });
    expect(within(section).getByText('Book the venue')).toBeTruthy();
    expect(screen.queryByText('Nothing yet')).toBeNull();
  });

  it('reads the next page from its cursor on N more', async () => {
    serve((url) => {
      if (!url.includes('/bots/ana/task-tabs/tasks?tab=others')) return undefined;
      return url.includes('before=') ? page(3, [task('t3', 'Order the chairs')], null) : page(3, [task('t1', 'Book the venue'), task('t2', 'Print the menus')], '2026-11-18|t2');
    });
    await show(<TeamWho who="ana" />, '/team/ana');
    const section = await screen.findByRole('region', { name: 'Assigned to others' });
    fireEvent.click(await within(section).findByRole('button', { name: '1 more' }));
    expect(await within(section).findByText('Order the chairs')).toBeTruthy();
    expect(reads.some((u) => u.includes('tab=others') && u.includes('before=2026-11-18%7Ct2'))).toBe(true);
    expect(within(section).queryByRole('button', { name: /more/ })).toBeNull();
  });
});

describe('Phone heads', () => {
  it('keeps an agent’s Settings on a phone', async () => {
    serve(() => undefined);
    await show(<TeamWho who="ana" />, '/team/ana');
    expect((await screen.findByRole('button', { name: 'Settings' })).hasAttribute('data-phone')).toBe(true);
  });
});
