import { QueryClientProvider, useQuery } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider, useLocation } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import type { TaskRequirement } from '@/api/schema';
import type * as conversations from '@/conversation';
import { AimContext, sendMessage, type Aim } from '@/conversation';
import { keys, queryClient } from '@/data';
import { matterWhen } from '@/features/company/exports';
import { Toasts } from '@/kit/Toast';
import { closeTask, coldOf, coldPage, forgetPlaces, hearListClicks, NEEDS_YOU, noteList, notePlace, openedFromList, openOf, openTasksOver, OVER_PAGE, pageSearch, withOpen, type ListRow, type Steps } from '@/lib';
import { useFollow } from '@/live/follow';
// eslint-disable-next-line no-restricted-imports -- the test hands the page a stream event, as the shell's startLive does
import { dispatch, installPatchers } from '@/live/patch';
import { fakePdf } from '@/test/fakePdf';
import { flowCountQuery, flowQuery, pipelinesQuery } from '@/features/tasks/routing';
import { taskFilesQuery, type TaskData } from './queries';
import { loadTask, openCold } from './routing';
import { answered, answering, onAnswered } from './answered';
import { PageAnswers, useAnswering } from './AskCard';
import { TaskChat, TaskPage } from './TaskPage';
import { Answer } from './Answer';
import { ChatDecision } from './Comments';
import { plainTaskUrl } from '@/test/taskReads';

/* The decision (plan/approvals.html): the thing asked about opens in the preview sheet from Review › in Comments, one
   box at its foot decides it, Approve is bound to what was shown, Request changes is a message to the agent. Made-up rows only; every answer is stubbed. */

vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn(() => () => {}) }));
// PDF.js has no canvas or worker here: a PDF reads as one page (test/fakePdf.ts).
// Each PDF read, by its address: which version a tab shows.
const pdfRead = vi.hoisted(() => [] as string[]);
vi.mock('@/features/library/pdf', () => ({ openPdf: vi.fn((src: string) => (pdfRead.push(src), Promise.resolve(fakePdf(1).open))) }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
// The conversation is tested in its own folder: here a stand-in with its foot and, while it may post, its message box.
vi.mock('@/conversation', async (orig) => ({
  ...(await orig<Conversations>()),
  Conversation: ({ foot, canPost = true, title }: { foot?: ReactNode; canPost?: boolean; title?: string }) => (
    <section aria-label={`Chat with ${title}`}>
      {foot}
      {canPost && <textarea aria-label={`Message ${title}`} />}
    </section>
  ),
  sendMessage: vi.fn(async () => null),
}));

type Conversations = typeof conversations;
type Reply = { status?: number; body: unknown; text?: string };
const sent: { url: string; body: Record<string, unknown> }[] = [];
/** The Idempotency-Key of each write, in order. */
const keysSent: (string | null)[] = [];
/** `url` as plainTaskUrl reads it; `sent`, as sent. */
let reply: (url: string, method: string, sent?: string) => Reply | Promise<Reply> | null = () => null;

const req = (more: Partial<TaskRequirement> = {}) =>
  ({ requirement_id: 'r1', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:s1'], asked_by: 'bot:lo', answer: null, standing: 'waiting', who: 'human:me', ...more }) as TaskRequirement;

const task = (more: Partial<TaskData> = {}): TaskData =>
  ({
    id: 't1',
    number: 12,
    version: 3,
    title: 'Send: Reply to the late-delivery claim',
    status: 'open',
    pipeline_id: 'p1',
    pipeline: { id: 'p1', name: 'Legal' },
    stage_id: 's2',
    stage: { id: 's2', name: 'Review' },
    next: { id: 's3', name: 'Done' },
    owner_id: 'bot:lo',
    conversation_id: 'c7',
    labels: [],
    created_at: '2026-11-01T10:00:00Z',
    documents: [],
    to_leave: [req()],
    links: [],
    ...more,
  }) as unknown as TaskData;

let shown = task();
const mail = {
  send: { id: 's1', subject: 'Re: Notice of claim', mailbox: 'legal@example.test', recipients: ['Dana Ruiz <dana@example.test>'], attachments: [{ part: 2, name: 'letter.pdf', size: 4096, type: 'application/pdf' }] },
  body: 'Dear Ms. Ruiz, our response is attached.',
  bodies: [],
  preview_complete: true,
  shown_hash: 'h-mail',
};

function base(url: string): Reply {
  if (url.includes('/api/v2/tasks/%2312') || url.endsWith('/api/v2/tasks/t1')) return { body: { task: shown, runs: [], children: [], can_comment: true, mover: true, can_close: true } };
  if (url.endsWith('/files?all=true')) return { body: { files: [] } };
  if (url.endsWith('/api/v2/email/sends/s1')) return { body: mail };
  if (url.endsWith('/api/v2/oks/r1')) return { body: { requirement_id: 'r1', subject: 'email_send:s1', content: {}, shown_hash: 'h-grant', standing: 'waiting', task_id: 't1' } };
  if (url.includes('/needs-you')) return { body: { items: [{ task: { id: 't1', number: 12, pipeline_id: 'p1' } }, { task: { id: 't9', number: 13, pipeline_id: 'p1' } }] } };
  if (url.includes('/api/v2/pipelines')) return { body: { pipelines: [] } };
  return { body: {} };
}

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  sent.length = 0;
  keysSent.length = 0;
  shown = task();
  reply = () => null;
  queryClient.clear();
  forgetPlaces();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  const actors = [{ id: 'bot:lo', kind: 'agent', name: 'Legal Owner' }];
  queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
  vi.stubGlobal('fetch', async (sentUrl: string, init?: RequestInit) => {
    const url = plainTaskUrl(String(sentUrl));
    const method = init?.method ?? 'GET';
    if (method !== 'GET') sent.push({ url, body: typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : init?.body instanceof FormData ? Object.fromEntries(init.body) : {} });
    if (method !== 'GET') keysSent.push(new Headers(init?.headers).get('Idempotency-Key'));
    const r = await (reply(url, method, String(sentUrl)) ?? base(url));
    if (r.text !== undefined) return new Response(r.text, { status: r.status ?? 200 });
    return new Response(JSON.stringify(r.body), { status: r.status ?? 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.mocked(sendMessage).mockClear();
});

/** A task's old address as a cold link opens it: over its board (lib taskAddress). */
function over(at: string): string {
  const [path = '', query = ''] = at.split('?');
  const words = Object.fromEntries(new URLSearchParams(query));
  const cold = coldOf(path, words);
  if (!cold) return at;
  const to = coldPage(cold, words);
  return `${to.to}?${new URLSearchParams(Object.entries(to.search).map(([k, v]) => [k, String(v)]))}`;
}

/** Where the person is, read as the task's own address would name it (`/tasks/<pipeline>/<n>/<tab>` and its words, the
    page's beside them) while a task is open over a page; the page's address once none is. */
function was(r: { state: { location: { pathname: string; search: unknown; searchStr: string; href: string } } }) {
  const l = r.state.location;
  const open = openOf(l.search as Record<string, unknown>);
  if (!open) return l;
  const { tab, ...words } = open.words;
  const pipeline = /^\/tasks\/([^/]+)/.exec(l.pathname)?.[1] ?? shown.pipeline_id;
  const pathname = `/tasks/${pipeline}/${open.task}${tab ? `/${tab}` : ''}`;
  const search: Record<string, unknown> = { ...pageSearch(l.search as Record<string, unknown>), ...words };
  const query = new URLSearchParams(Object.entries(search).map(([k, v]) => [k, String(v)])).toString();
  const searchStr = query ? `?${query}` : '';
  return { pathname, search, searchStr, href: pathname + searchStr };
}

/** A press on a row of Needs you (its list's empty `data-list`), as Needs you draws it. */
const pressRow = (router: { navigate: (o: { href: string }) => Promise<void> }, href: string) => pressCard(router, href, '');

/** A press on a task's card on its board (in the board's `data-list`), as the board draws it. */
function pressCard(router: { navigate: (o: { href: string }) => Promise<void> }, href: string, list: string): Promise<void> {
  const board = document.createElement('div');
  board.dataset.list = list;
  const card = document.createElement('a');
  let went: Promise<void> = Promise.resolve();
  card.addEventListener('click', () => (went = router.navigate({ href })));
  board.append(card);
  document.body.append(board);
  card.click();
  board.remove();
  return went;
}

function show(node: ReactNode, at: string) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => undefined} />
        <Toasts />
        {node}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [over(at)] }) });
  // as the app does: a task opens over the page it was opened on, and each address shown is noted (a board's words)
  openTasksOver(router);
  hearListClicks(document);
  const note = (l: typeof router.state.location) => notePlace(l.pathname, l.searchStr, l.search as Record<string, unknown>, l.state);
  note(router.state.location);
  router.subscribe('onResolved', (e) => note(e.toLocation));
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const decision = () => screen.findByRole('region', { name: 'The decision' });
/** The task as the task modal draws it: its page with the address's tab (Details, or a thing in the preview sheet),
    and Comments beside it. */
function Modal({ n = '12' }: { n?: string }) {
  const tab = useLocation({ select: (l) => openOf(l.search as Record<string, unknown>)?.words.tab });
  return (
    <>
      <TaskPage task={n} tab={tab} />
      <TaskChat task={n} />
    </>
  );
}
/** The preview named `name` (on a computer in place of Details, on a phone a sheet), and the decision at its foot. */
const sheet = (name: string) => waitFor(() => screen.queryByRole('dialog', { name }) ?? screen.getByRole('region', { name: `${name} preview` }));
const footer = async (name: string) => within(await sheet(name)).findByRole('region', { name: 'The decision' });
const ready = async (box: HTMLElement) => {
  const approve = within(box).getByRole('button', { name: 'Approve' });
  await waitFor(() => expect(approve).toHaveProperty('disabled', false));
  return approve;
};

describe('the thing opens in the preview sheet', () => {
  it('a file it shows waits on the person as Review › in Comments, opening it with its decision @approvals', async () => {
    const brief = {
      id: 'f9',
      name: 'brief.pdf',
      title: 'Brief',
      mime: 'application/pdf',
      archived: false,
      current_version: 1,
      links: [],
      writers: [],
      versions: [{ n: 1, by: 'bot:lo', created_at: '2026-11-01T10:00:00Z', mime: 'application/pdf', size: 10, url: '/api/v2/files/f9?v=1', answers: [], ask: null }],
    };
    shown = task({ documents: [{ file_id: 'd1', name: 'Notes', kind: 'markdown', version: 1 }] as never, to_leave: [req({ shows: ['file:f9@1'], line: 'OK the brief?' })] });
    reply = (url) => (url.endsWith('/files?all=true') ? { body: { files: [brief] } } : url.endsWith('/oks/r1') ? { body: { subject: 'file:f9@1', shown_hash: 'h1', content: {} } } : null);
    // on Details, as the person left it (a task opened with nothing named opens what waits by itself)
    const router = show(<Modal />, '/tasks/p1/12/details');
    const card = await screen.findByRole('region', { name: 'Waits on you' });
    expect(within(card).getByText('Brief')).toBeTruthy();
    // its Approve is never in Comments, unseen
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    fireEvent.click(within(card).getByRole('button', { name: 'Review ›' }));
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/p1/12/brief'));
    expect(await footer('Brief')).toBeTruthy();
  });

  it('a PDF to sign is one Review › over the review page it also shows; its preview’s decision carries the review pill @approvals', async () => {
    const pdf = {
      id: 'f9',
      name: 'declaration.pdf',
      title: 'declaration.pdf',
      mime: 'application/pdf',
      archived: false,
      current_version: 1,
      links: [],
      writers: [],
      versions: [{ n: 1, by: 'bot:lo', created_at: '2026-11-01T10:00:00Z', mime: 'application/pdf', size: 10, url: '/api/v2/files/f9?v=1', answers: [], ask: null }],
    };
    const review = { id: 'k1', title: 'Review: second opinion', status: 'open', owner_id: 'bot:lo', role: 'review' };
    shown = task({
      title: 'Search warrant',
      documents: [{ file_id: 'd1', name: 'Review', kind: 'page', version: 2 }] as never,
      to_leave: [req({ shows: ['file:f9@1', 'page:d1@2'], line: 'Sign the declaration' })],
    });
    reply = (url) =>
      url.endsWith('/files?all=true')
        ? { body: { files: [pdf] } }
        : url.endsWith('/api/v2/tasks/t1') || url.includes('/api/v2/tasks/%2312')
          ? { body: { task: shown, runs: [], children: [review], can_comment: true, mover: true } }
          : null;
    const router = show(<Modal />, '/tasks/p1/12');
    // one Review › for the one ask: the PDF it is about, never the review page beside it
    const reviews = await screen.findAllByRole('button', { name: 'Review ›' });
    expect(reviews).toHaveLength(1);
    fireEvent.click(reviews[0]!);
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/p1/12/declaration-pdf'));
    expect(await within(await sheet('declaration')).findByRole('region', { name: 'declaration.pdf' })).toBeTruthy();
    const box = await footer('declaration');
    expect(within(box).getByText('Review running')).toBeTruthy();
    // the stream follows the review, so its end or reopening reaches the pill (live/patch.test.ts lands it)
    expect(vi.mocked(useFollow)).toHaveBeenCalledWith({ task: 'k1' });
  });

  it('shows the version the ask pinned, not a newer one, and Approve binds to what was shown @approvals', async () => {
    const at = (n: number) => ({ n, by: 'bot:lo', created_at: '2026-11-01T10:00:00Z', mime: 'application/pdf', size: 10, url: `/api/v2/files/f9?v=${n}`, answers: [], ask: null });
    const pdf = { id: 'f9', name: 'declaration.pdf', title: 'declaration.pdf', mime: 'application/pdf', archived: false, current_version: 2, links: [], writers: [], versions: [at(1), at(2)] };
    shown = task({ title: 'Search warrant', to_leave: [req({ shows: ['file:f9@1'], line: 'Sign the declaration' })] });
    reply = (url) =>
      url.endsWith('/files?all=true') ? { body: { files: [pdf] } } : url.endsWith('/oks/r1') ? { body: { subject: 'file:f9@1', shown_hash: 'h-v1', content: { file: 'f9', version: 1 } } } : null;
    show(<Modal />, '/tasks/p1/12/declaration-pdf');
    expect(await screen.findByRole('region', { name: 'declaration.pdf' })).toBeTruthy();
    expect(pdfRead.at(-1)).toBe('/api/v2/files/f9?v=1');
    // an older version is read, not signed
    expect(screen.queryByRole('button', { name: 'Sign' })).toBeNull();
    const box = await footer('declaration');
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r1/ok', body: { shown_hash: 'h-v1' } }));
  });

  const twoPdfs = () => {
    const at = (id: string, n: number) => ({ n, by: 'bot:lo', created_at: '2026-11-01T10:00:00Z', mime: 'application/pdf', size: 10, url: `/api/v2/files/${id}?v=${n}`, answers: [], ask: null });
    const pdf = (id: string, name: string) => ({ id, name, title: name, mime: 'application/pdf', archived: false, current_version: 3, links: [], writers: [], versions: [at(id, 1), at(id, 2), at(id, 3)] });
    const asks = (met: boolean) => [req({ shows: ['file:f9@1'], line: 'Sign A' }), req({ requirement_id: 'r3', shows: ['file:f8@2'], line: 'Sign B', ...(met && { met: true, may: [] }) })];
    shown = task({ title: 'Two declarations', to_leave: asks(false) });
    return { files: [pdf('f9', 'a.pdf'), pdf('f8', 'b.pdf')], after: task({ title: 'Two declarations', to_leave: asks(true) }) };
  };

  it('the ask the address names (a card opened it) is on screen at its pinned version, Review › keeps it, Approve answers it, and the next ask opens after @approvals', async () => {
    const { files, after } = twoPdfs();
    reply = (url, method) =>
      method === 'POST' && url.endsWith('/asks/r3/ok')
        ? { body: { task: after } }
        : url.endsWith('/files?all=true')
          ? { body: { files } }
          : url.endsWith('/oks/r3')
            ? { body: { subject: 'file:f8@2', shown_hash: 'h-b2', content: { file: 'f8', version: 2 } } }
            : null;
    const router = show(<Modal />, '/tasks/p1/12/b-pdf?ask=r3&chat=agent%3Alo&via=thread&vs=1');
    expect(await screen.findByRole('region', { name: 'b.pdf' })).toBeTruthy();
    expect(pdfRead.at(-1)).toBe('/api/v2/files/f8?v=2'); // the version r3 pinned
    expect((was(router).search as { ask?: string }).ask).toBe('r3');
    const box = await footer('b');
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r3/ok', body: { shown_hash: 'h-b2' } }));
    // then the next ask waiting (r1) opens for itself, its tab, the thread beside it kept
    await waitFor(() => expect((was(router).search as { ask?: string }).ask).toBe('r1'));
    expect(was(router).pathname).toBe('/tasks/p1/12/a-pdf');
    expect(was(router).searchStr).toContain('chat=agent');
    expect(was(router).searchStr).not.toContain('vs='); // the next page at its own pinned version
  });

  it('on a computer, a task opened with nothing named opens the first file that waits; its Approve steps to the next in place, never back @approvals', async () => {
    const { files } = twoPdfs();
    const asks = (met: boolean) => [req({ shows: ['file:f9@1'], line: 'Sign A', ...(met && { met: true, may: [] }) }), req({ requirement_id: 'r3', shows: ['file:f8@2'], line: 'Sign B' })];
    const after = task({ title: 'Two declarations', to_leave: asks(true) });
    reply = (url, method) =>
      method === 'POST' && url.endsWith('/asks/r1/ok')
        ? { body: { task: (shown = after) } }
        : url.endsWith('/files?all=true')
          ? { body: { files } }
          : url.endsWith('/oks/r1')
            ? { body: { subject: 'file:f9@1', shown_hash: 'h-a1', content: { file: 'f9', version: 1 } } }
            : null;
    const router = show(<Modal />, '/tasks/p1/12');
    const entries = router.history.length;
    // the first ask's file, opened by itself in place
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/p1/12/a-pdf'));
    fireEvent.click(await ready(await footer('a')));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r1/ok', body: { shown_hash: 'h-a1' } }));
    // then the next one, in its place: Back leaves the task, never steps through the answered one
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/p1/12/b-pdf'));
    expect(await footer('b')).toBeTruthy();
    expect(router.history.length).toBe(entries);
  });

  it('answered, then closed before the answer is read back: the next ask never opens the task again @approvals', async () => {
    const { files } = twoPdfs();
    reply = (url) => (url.endsWith('/files?all=true') ? { body: { files } } : null);
    const router = show(<TaskPage task="12" tab="b-pdf" />, '/tasks/p1/12/b-pdf?ask=r3');
    expect(await screen.findByRole('region', { name: 'b.pdf' })).toBeTruthy();
    // the answer lands while the task as read still has r3 waiting: the next ask waits for the read
    answering('t1', 'r3');
    act(() => answered());
    await act(() => router.navigate({ to: '/tasks/p1', search: {}, replace: true } as never));
    await act(async () => {});
    expect(openOf(router.state.location.search as Record<string, unknown>)).toBeFalsy();
  });

  it('a refused answer to the ask the address names leaves the person on its file, at its version @approvals', async () => {
    const { files } = twoPdfs();
    reply = (url, method) =>
      method === 'POST' && url.endsWith('/asks/r3/ok')
        ? { status: 422, body: { error: { code: 'ok_refused', detail: 'This OK is no longer asked.' } } }
        : url.endsWith('/files?all=true')
          ? { body: { files } }
          : url.endsWith('/oks/r3')
            ? { body: { subject: 'file:f8@2', shown_hash: 'h-b2', content: { file: 'f8', version: 2 } } }
            : null;
    const router = show(<Modal />, '/tasks/p1/12/b-pdf?ask=r3');
    expect(await screen.findByRole('region', { name: 'b.pdf' })).toBeTruthy();
    const box = await footer('b');
    fireEvent.click(await ready(box));
    expect(await within(box).findByText('This OK is no longer asked.')).toBeTruthy();
    expect(screen.getByRole('region', { name: 'b.pdf' })).toBeTruthy();
    expect(pdfRead.at(-1)).toBe('/api/v2/files/f8?v=2');
    expect(was(router).pathname).toBe('/tasks/p1/12/b-pdf');
  });

  it('opens the version the address names over the one the ask pinned @approvals', async () => {
    const at = (n: number) => ({ n, by: 'bot:lo', created_at: '2026-11-01T10:00:00Z', mime: 'application/pdf', size: 10, url: `/api/v2/files/f9?v=${n}`, answers: [], ask: null });
    const pdf = { id: 'f9', name: 'declaration.pdf', title: 'declaration.pdf', mime: 'application/pdf', archived: false, current_version: 2, links: [], writers: [], versions: [at(1), at(2)] };
    shown = task({ title: 'Search warrant', to_leave: [req({ shows: ['file:f9@1'], line: 'Sign the declaration' })] });
    reply = (url) => (url.endsWith('/files?all=true') ? { body: { files: [pdf] } } : null);
    show(<TaskPage task="12" tab="declaration-pdf" />, '/tasks/p1/12/declaration-pdf?v=2');
    expect(await screen.findByRole('region', { name: 'declaration.pdf' })).toBeTruthy();
    await waitFor(() => expect(pdfRead.at(-1)).toBe('/api/v2/files/f9?v=2'));
  });

  it('reads a pinned version the file’s listing no longer reaches by the file’s id @approvals', async () => {
    // its newest version is another type: the pinned one is drawn by its own type, read from its meta
    const v2 = { n: 2, by: 'bot:lo', created_at: '2026-11-02T10:00:00Z', mime: 'text/plain', size: 10, url: '/api/v2/files/f9?v=2', answers: [], ask: null };
    const pdf = { id: 'f9', name: 'declaration.txt', title: 'declaration.pdf', mime: 'text/plain', archived: false, current_version: 2, links: [], writers: [], versions: [v2] };
    shown = task({ title: 'Search warrant', to_leave: [req({ shows: ['file:f9@1'], line: 'Sign the declaration' })] });
    reply = (url) =>
      url.endsWith('/files?all=true')
        ? { body: { files: [pdf] } }
        : url.endsWith('/api/v2/files/f9/meta?v=1')
          ? { body: { name: 'declaration.pdf', content_type: 'application/pdf', size: 10 } }
          : null;
    show(<TaskPage task="12" tab="declaration-pdf" />, '/tasks/p1/12/declaration-pdf');
    expect(await screen.findByRole('region', { name: 'declaration.pdf' })).toBeTruthy();
    expect(pdfRead.at(-1)).toBe('/api/v2/files/f9?v=1');
    expect(screen.queryByRole('button', { name: 'Sign' })).toBeNull();
  });

  it.each([
    { held: 'its own versions read holds it', poster: '/api/v2/files/f9/poster?v=1' },
    { held: 'only its id reaches it', poster: null },
  ])('draws a pinned older video past the listing with its own still, never the current one’s: $held @approvals', async ({ poster }) => {
    const at = (n: number) => ({ n, by: 'bot:lo', created_at: `2026-11-0${n}T10:00:00Z`, mime: 'video/mp4', size: 10, url: `/api/v2/files/f9?v=${n}`, answers: [], ask: null, poster_url: `/api/v2/files/f9/poster?v=${n}` });
    const clip = { id: 'f9', name: 'cut.mp4', title: 'cut.mp4', mime: 'video/mp4', archived: false, current_version: 2, links: [], writers: [], versions: [at(2)] };
    shown = task({ title: 'Search warrant', to_leave: [req({ shows: ['file:f9@1'], line: 'Approve the cut' })] });
    // the file's own versions read: v1 with its still, or (past the newest it keeps) none
    reply = (url, _method, sent) =>
      sent?.endsWith('/files?all=true&file=f9')
        ? { body: { files: [{ ...clip, versions: poster ? [at(2), at(1)] : [at(2)] }] } }
        : url.endsWith('/files?all=true')
          ? { body: { files: [clip] } }
          : url.endsWith('/api/v2/files/f9/meta?v=1')
            ? { body: { name: 'cut.mp4', content_type: 'video/mp4', size: 10 } }
            : null;
    show(<TaskPage task="12" tab="cut-mp4" />, '/tasks/p1/12/cut-mp4');
    const video = await screen.findByLabelText('cut.mp4');
    expect(video.getAttribute('src')).toContain('v=1');
    expect(video.getAttribute('poster')).toBe(poster);
  });

  it('a file the ask is about on another task opens in the preview, read by its id, never the review beside it @approvals', async () => {
    shown = task({
      title: 'Search warrant',
      documents: [{ file_id: 'd1', name: 'Review', kind: 'markdown', version: 1 }] as never,
      to_leave: [req({ shows: ['file:x9@1', 'page:d1@1'], line: 'Sign the declaration' })],
    });
    reply = (url) =>
      url.endsWith('/api/v2/files/x9/info')
        ? { body: { file: { id: 'x9', name: 'declaration.pdf', title: 'Declaration', mime: 'application/pdf', version: 2, size: 10 } } }
        : url.endsWith('/api/v2/files/x9/versions')
          ? { body: { versions: [{ version: 1, mime: 'application/pdf', name: 'declaration.pdf', size: 10 }, { version: 2, current: true, mime: 'application/pdf', name: 'declaration.pdf', size: 10 }] } }
          : null;
    const router = show(<Modal />, '/tasks/p1/12');
    // one Review ›, named once its record is read
    const card = await screen.findByRole('region', { name: 'Waits on you' });
    await waitFor(() => expect(within(card).getByText('Declaration')).toBeTruthy());
    expect(screen.getAllByRole('button', { name: 'Review ›' })).toHaveLength(1);
    fireEvent.click(within(card).getByRole('button', { name: 'Review ›' }));
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/p1/12/file'));
    await waitFor(() => expect(pdfRead.at(-1)).toBe('/api/v2/files/x9/versions/1'));
  });
});

describe('the decision', () => {
  it('clears the request-changes draft when a different approval starts waiting', async () => {
    // an OK with nothing to read first is answered in Comments
    shown = task({ to_leave: [req({ shows: [] })] });
    show(<TaskChat task="12" />, '/tasks/p1/12');
    const chat = await screen.findByRole('region', { name: 'Chat with Legal Owner' });
    fireEvent.click(within(await decision()).getByRole('button', { name: 'Request changes' }));
    fireEvent.change(within(chat).getByRole('textbox', { name: 'What should change?' }), { target: { value: 'Update the email subject' } });

    const next = req({ requirement_id: 'r2', shows: [], line: 'Check the brief?' });
    act(() => {
      queryClient.setQueryData<TaskData>(keys.tasks.detail('t1'), (t) => t && { ...t, version: t.version + 1, to_leave: [next] });
    });

    expect(await within(chat).findByText('Check the brief?')).toBeTruthy();
    const box = within(chat).getByRole('region', { name: 'The decision' });
    expect(within(box).queryByRole('textbox', { name: 'What should change?' })).toBeNull();
    expect(within(chat).getByRole('textbox', { name: 'Message Legal Owner' })).toBeTruthy();
    fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
    expect(within(box).getByRole('textbox', { name: 'What should change?' })).toHaveProperty('value', '');
  });

  it('keeps the decision being sent in view, and never turns into another ask on the email’s tab', async () => {
    const next = req({ requirement_id: 'r2', shows: [], line: 'Check the brief?' });
    shown = task({ to_leave: [req(), next] });
    let respond!: (r: Reply) => void;
    reply = (url, method) =>
      method === 'POST' && url.endsWith('/asks/r1/ok')
        ? new Promise((resolve) => { respond = resolve; })
        : null;
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    const box = await footer('Email');
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)?.url).toBe('/api/v2/tasks/t1/asks/r1/ok'));
    expect(within(box).getByText('Email to Dana Ruiz')).toBeTruthy();
    expect(within(box).queryByText('Check the brief?')).toBeNull();
    await act(async () => respond({ body: { task: task({ to_leave: [req({ met: true, may: [] }), next] }) } }));
    await waitFor(() => expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull());
    expect(within(await sheet('Email')).queryByText('Check the brief?')).toBeNull();
  });

  it('two sends on one task: each email tab approves its own send with its own hash @approvals', async () => {
    const second = { ...mail, send: { ...mail.send, id: 's2', subject: 'Records enclosed', recipients: ['Lee Park <lee@example.test>'] }, shown_hash: 'h-mail-2' };
    shown = task({ to_leave: [req(), req({ requirement_id: 'r2', shows: ['email:s2'] })] });
    reply = (url) =>
      url.endsWith('/api/v2/email/sends/s2')
        ? { body: second }
        : url.endsWith('/api/v2/oks/r2')
          ? { body: { requirement_id: 'r2', subject: 'email_send:s2', content: {}, shown_hash: 'h-grant-2', standing: 'waiting', task_id: 't1' } }
          : null;
    show(<TaskPage task="12" tab="email-2" />, '/tasks/p1/12/email-2');
    const box = await decision();
    expect(await within(box).findByText('Email to Lee Park')).toBeTruthy();
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r2/ok', body: { shown_hash: 'h-mail-2' } }));
  });

  const secondSend = () => {
    const second = { ...mail, send: { ...mail.send, id: 's2', subject: 'Records enclosed', recipients: ['Lee Park <lee@example.test>'] }, shown_hash: 'h-mail-2' };
    const okTwo = { requirement_id: 'r2', subject: 'email_send:s2', content: {}, shown_hash: 'h-grant-2', standing: 'waiting', task_id: 't1' };
    reply = (url) => (url.endsWith('/api/v2/email/sends/s2') ? { body: second } : url.endsWith('/api/v2/oks/r2') ? { body: okTwo } : null);
  };

  it('off its preview an email’s OK is a pointer in Comments, its preview never read @approvals', async () => {
    const got: string[] = [];
    reply = (url) => {
      got.push(url);
      return null;
    };
    shown = task({ documents: [{ file_id: 'd1', name: 'Notes', kind: 'markdown', version: 1 }] as never });
    show(<Modal />, '/tasks/p1/12');
    const pointer = await screen.findByRole('region', { name: 'Waits on you' });
    expect(within(pointer).getByRole('button', { name: 'Review ›' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull();
    expect(got.filter((u) => u.includes('/api/v2/email/sends/'))).toEqual([]);
  });

  it('Comments never approves an email unseen: beside an email’s preview it points to each @approvals', async () => {
    secondSend();
    shown = task({ to_leave: [req(), req({ requirement_id: 'r2', shows: ['email:s2'] })] });
    show(<TaskChat task="12" />, '/tasks/p1/12/email-2');
    expect(await screen.findAllByRole('button', { name: 'Review ›' })).toHaveLength(2);
    expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
  });

  it('an email whose send has no OK to give shows no decision, in Comments or its preview @approvals', async () => {
    secondSend();
    shown = task({ to_leave: [req(), req({ requirement_id: 'r2', shows: ['email:s2'], met: true, may: [] })] });
    show(<TaskChat task="12" />, '/tasks/p1/12/email-2');
    await waitFor(() => expect(queryClient.getQueryState(taskFilesQuery('t1').queryKey)?.status).toBe('success'));
    expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull();
    cleanup();
    show(<TaskPage task="12" tab="email-2" />, '/tasks/p1/12/email-2');
    expect(await screen.findByRole('heading', { name: 'Records enclosed' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull();
  });

  it('Approve sends the hash of the email as shown, then offers Undo @approvals', async () => {
    reply = (url, method) => {
      if (method === 'POST' && url.endsWith('/asks/r1/ok')) return { body: { task: task({ to_leave: [req({ met: true, may: ['undo'], answer: { id: 'a1', value: 'ok', by: 'human:me', at: '2026-11-19T10:00:00Z', note: null } })] }) } };
      if (method === 'POST' && url.includes('/undo')) return { body: { task: task() } };
      return null;
    };
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    fireEvent.click(await ready(await decision()));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r1/ok', body: { shown_hash: 'h-mail' } }));
    fireEvent.click(await screen.findByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(sent.at(-1)?.url).toBe('/api/v2/answers/a1/undo'));
  });

  it('holds the box with Approve busy while the server restarts, then sends the same answer again @approvals', async () => {
    let restarting = true;
    reply = (url, method) => {
      if (method !== 'POST' || !url.endsWith('/asks/r1/ok')) return null;
      // The proxy's answer while the server restarts (backend/caddy_assets.py HOLD_BODY), without its 5 s Retry-After.
      if (restarting) return { status: 503, body: null, text: 'Tico is starting. Try again in a few seconds.' };
      return { body: { task: task({ to_leave: [req({ met: true, may: [] })] }), answer_id: 'a9' } };
    };
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    const box = await decision();
    const approve = await ready(box);
    fireEvent.click(approve);
    await waitFor(() => expect(keysSent).toHaveLength(1));
    expect(approve.getAttribute('aria-busy')).toBe('true');
    expect(approve).toHaveProperty('disabled', true);
    fireEvent.click(approve);
    restarting = false;
    expect(await screen.findByRole('button', { name: 'Undo' })).toBeTruthy();
    expect(keysSent).toEqual([keysSent[0], keysSent[0]]);
  });

  it('Undo takes back the answer the OK names, when the server gives its id @approvals', async () => {
    reply = (url, method) => {
      if (method === 'POST' && url.endsWith('/asks/r1/ok')) return { body: { task: task({ to_leave: [req({ met: true, may: [] })] }), answer_id: 'a9' } };
      if (method === 'POST' && url.includes('/undo')) return { body: { task: task() } };
      return null;
    };
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    fireEvent.click(await ready(await decision()));
    fireEvent.click(await screen.findByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(sent.at(-1)?.url).toBe('/api/v2/answers/a9/undo'));
  });

  it('says Changed when what it shows moved, and takes a new press for the new one @approvals', async () => {
    let hash = 'h1';
    reply = (url, method) => {
      if (url.endsWith('/oks/r1')) return { body: { subject: 'file:f9@1', shown_hash: hash, content: {} } };
      if (method === 'POST' && url.endsWith('/asks/r1/ok')) {
        if ((sent.at(-1)?.body.shown_hash as string) === 'h1') {
          hash = 'h2';
          return { status: 409, body: { error: { code: 'task_changed', detail: 'What you saw is not what is asked now. Open it again.' } } };
        }
        return { body: { task: task({ to_leave: [req({ met: true, may: [] })] }) } };
      }
      return null;
    };
    shown = task({ to_leave: [req({ shows: ['file:f9@1'], line: 'OK the brief?' })] });
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    const box = await decision();
    fireEvent.click(await ready(box));
    expect(await within(box).findByText('Changed')).toBeTruthy();
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ shown_hash: 'h2' }));
    expect(sent.filter((x) => x.url.endsWith('/ok'))).toHaveLength(2);
  });

  it('a page’s Request changes sends the version the card showed when it opened @approvals', async () => {
    reply = (url, method) => {
      if (url.endsWith('/oks/r1')) return { status: 404, body: { error: { code: 'not_found' } } };
      if (method === 'POST' && url.endsWith('/asks/r1/answer')) return { body: { task: task({ to_leave: [req({ kind: 'page', met: true, may: [] })] }) } };
      return null;
    };
    const page = { file_id: 'f9', version: 2, ref: 'page:f9@2' };
    shown = task({ visit_id: 'v4', to_leave: [req({ kind: 'page', shows: [], line: 'Go live page', page } as Partial<TaskRequirement>)] } as Partial<TaskData>);
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    const box = await decision();
    fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
    fireEvent.change(within(box).getByRole('textbox', { name: 'What should change?' }), { target: { value: 'Shorter' } });
    fireEvent.click(within(box).getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ value: 'no', note: 'Shorter', page_version: 'f9@2', visit_id: 'v4' }));
  });

  it('Request changes sends only the remaining attachment with the original page and visit @approvals', async () => {
    reply = (url, method) => {
      if (url.endsWith('/oks/r1')) return { status: 404, body: { error: { code: 'not_found' } } };
      if (method === 'POST' && url.endsWith('/asks/r1/answer')) return { body: { task: task({ to_leave: [req({ kind: 'page', met: true, may: [] })] }) } };
      return null;
    };
    const page = { file_id: 'f9', version: 2, ref: 'page:f9@2' };
    shown = task({ visit_id: 'v4', to_leave: [req({ kind: 'page', shows: [], line: 'Go live page', page } as Partial<TaskRequirement>)] } as Partial<TaskData>);
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    const box = await decision();
    fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
    const picker = box.querySelector<HTMLInputElement>('input[type=file]')!;
    const shot = new File(['shot'], 'shot.png', { type: 'image/png' });
    fireEvent.click(within(box).getByRole('button', { name: 'Attach a file' }));
    fireEvent.change(picker, { target: { files: [shot] } });
    fireEvent.click(within(box).getByRole('button', { name: 'Cancel' }));
    fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
    expect(within(box).queryByRole('button', { name: 'Remove shot.png' })).toBeNull();
    const line = within(box).getByRole('textbox', { name: 'What should change?' });
    fireEvent.paste(line, { clipboardData: { files: [shot, new File(['other'], 'other.txt')] } });
    fireEvent.click(within(box).getByRole('button', { name: 'Remove other.txt' }));
    expect(within(box).getByRole('button', { name: 'Send' })).toHaveProperty('disabled', true);
    fireEvent.change(within(box).getByRole('textbox', { name: 'What should change?' }), { target: { value: 'Shorter' } });
    fireEvent.click(within(box).getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/uploads/tasks/t1/asks/r1/answer', body: { value: 'no', note: 'Shorter', page_version: 'f9@2', visit_id: 'v4', files: shot } }));
  });

  it('a page’s Approve refused for a newer version says the server’s reason in the card @approvals', async () => {
    // The body exactly as the server sends a task refusal (backend/request_guard.py): flat, the code beside its detail.
    const refusal = { error: 'task_changed', detail: 'A newer version is submitted. Look again.', retryable: false, approval: { document: true, visit_id: 'v4', file_id: 'f9', version: 2 } };
    reply = (url, method) => {
      if (url.endsWith('/oks/r1')) return { status: 404, body: { error: { code: 'not_found' } } };
      if (method === 'POST' && url.endsWith('/asks/r1/answer')) return { status: 409, body: refusal };
      return null;
    };
    const page = { file_id: 'f9', version: 1, ref: 'page:f9@1' };
    shown = task({ visit_id: 'v4', to_leave: [req({ kind: 'page', shows: [], line: 'Go live page', page } as Partial<TaskRequirement>)] } as Partial<TaskData>);
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    const box = await decision();
    fireEvent.click(await ready(box));
    expect(await within(box).findByText('A newer version is submitted. Look again.')).toBeTruthy();
    expect(within(box).queryByText('Conflict')).toBeNull();
  });

  it('a page’s Approve sends the version the card shows @approvals', async () => {
    reply = (url, method) => {
      if (url.endsWith('/oks/r1')) return { status: 404, body: { error: { code: 'not_found' } } };
      if (method === 'POST' && url.endsWith('/asks/r1/answer')) return { body: { task: task({ to_leave: [req({ kind: 'page', met: true, may: [] })] }) } };
      return null;
    };
    const page = { file_id: 'f9', version: 2, ref: 'page:f9@2' };
    shown = task({ visit_id: 'v4', to_leave: [req({ kind: 'page', shows: [], line: 'Go live page', page } as Partial<TaskRequirement>)] } as Partial<TaskData>);
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    fireEvent.click(await ready(await decision()));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r1/answer', body: { value: 'ok', page_version: 'f9@2', visit_id: 'v4' } }));
  });

  it('Approve sends the revision open in the preview when it differs from the submitted revision @approvals', async () => {
    reply = (url, method) => {
      if (url.endsWith('/oks/r1')) return { status: 404, body: { error: { code: 'not_found' } } };
      if (method === 'POST' && url.endsWith('/asks/r1/answer')) return { status: 409, body: { error: { code: 'task_changed', detail: 'The page changed. Look again.' } } };
      return null;
    };
    const page = { file_id: 'f9', version: 2, ref: 'page:f9@2' };
    shown = task({ visit_id: 'v4', to_leave: [req({ kind: 'page', shows: [], line: 'Go live page', page })] });
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file?v=1');
    const box = await decision();
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ value: 'ok', page_version: 'f9@1', visit_id: 'v4' }));
    expect(await within(box).findByText('The page changed. Look again.')).toBeTruthy();
  });

  /** The task, drawn only while the address is the task's: the list it was opened from is another page. Its page
      opens the thing the address names (Review ›, a card) in the preview; `comments` draws Comments beside it. */
  function OnTask({ comments = false }: { comments?: boolean }) {
    // the task over the page while the address names it, as the task modal draws it
    const open = useLocation({ select: (l) => openOf(l.search as Record<string, unknown>)?.task });
    const tab = useLocation({ select: (l) => openOf(l.search as Record<string, unknown>)?.words.tab });
    if (open !== '12') return null;
    return comments ? <Modal /> : <TaskPage task="12" tab={tab} />;
  }
  const approved = (more: Partial<TaskData> = {}) => {
    reply = (url, method) => (method === 'POST' && url.endsWith('/asks/r1/ok') ? { body: { task: task({ to_leave: [req({ met: true, may: [] })], ...more }), answer_id: 'a9' } } : null);
  };

  it('opened from Needs you, Approve closes the task once nothing on it waits on the person: back to the list as it was, Undo offered @approvals', async () => {
    approved();
    const router = show(<OnTask />, '/needs-you?view=all');
    await act(() => pressRow(router, '/tasks/p1/12/email'));
    fireEvent.click(await ready(await decision()));
    await waitFor(() => expect(was(router).pathname).toBe('/needs-you'));
    expect(was(router).search).toEqual({ view: 'all' });
    // stepped back, not pushed: the list is where it was in the history
    expect(router.history.canGoBack()).toBe(false);
    expect(await screen.findByRole('button', { name: 'Undo' })).toBeTruthy();
  });

  it('Approve stays on the task while Needs you still names it for something else (a paid render to reconcile) @approvals', async () => {
    approved();
    const row = { id: 't1', number: 12, pipeline_id: 'p1', title: 'Order' };
    queryClient.setQueryData(['flow'], { count: 1, items: [row], requests: [], task_ids: ['t1'], waits: { t1: ['r1', 'reconcile:render-1'] } } as never);
    const router = show(<OnTask />, '/needs-you');
    await act(() => pressRow(router, '/tasks/p1/12/email'));
    fireEvent.click(await ready(await decision()));
    expect(await screen.findByRole('button', { name: 'Undo' })).toBeTruthy();
    await act(async () => {});
    expect(was(router).pathname).toMatch(/^\/tasks\/p1\/12/);
    expect((queryClient.getQueryData(['flow']) as { task_ids: string[] }).task_ids).toEqual(['t1']);
  });

  describe('Needs you, as the server takes the answer', () => {
    // Needs you as the server lists it: an OK on task 12 (t1) until it is taken, and one on task 13 (t9)
    const need = (id: string, n: number, rid: string) => ({
      kind: 'ask',
      id: `v1:${rid}`,
      task_id: id,
      requirement_id: rid,
      line: 'Send it?',
      since: '2026-11-18T09:00:00Z',
      task: { id, number: n, title: `Task ${n}`, pipeline_id: 'p1' },
      ask: { kind: 'ok', requirement_id: rid, asked_by: 'bot:lo' },
    });
    let open = true;
    const listed = (): Reply => ({ body: { items: [...(open ? [need('t1', 12, 'r1')] : []), need('t9', 13, 'r9')], next: null } });
    // the count the server gives: two while task 12 waits, one after; `told` in its place when a test says so
    let told: number | null = null;
    const counted = (): Reply => ({ body: { count: told ?? (open ? 2 : 1), flow_count: 0 } });
    // a read of the list or the count to hold back (`late`), else what the server says now; how many of each were read
    const held: { list: Promise<Reply> | null; count: Promise<Reply> | null } = { list: null, count: null };
    const reads = { list: 0, count: 0 };
    let take!: () => void;
    // the answer refused, and Needs you not to be read after it (refusals: nothing tries again)
    let down = false;
    const fails: Reply = { status: 422, body: { error: { code: 'ok_refused', detail: 'This OK is no longer asked.' } } };
    const serveNeeds = () => {
      open = true;
      told = null;
      down = false;
      held.list = held.count = null;
      const taken = new Promise<void>((done) => (take = done));
      reply = (url, method) => {
        if (method === 'POST' && url.endsWith('/asks/r1/ok'))
          return taken.then(() => (down ? fails : ((open = false), { body: { task: task({ to_leave: [req({ met: true, may: [] })] }), answer_id: 'a9' } })));
        const which = method !== 'GET' ? null : url.includes('/needs-you?limit=') ? 'list' : url.includes('/needs-you?count=true') ? 'count' : null;
        if (!which) return null;
        reads[which]++;
        if (down) return fails;
        const late = held[which];
        held[which] = null;
        return late ?? (which === 'list' ? listed() : counted());
      };
    };
    /** As the shell does on a task's page: the list and the menu's count, each read while shown (`count`: the count
        alone, as on a page that marks no task, a link straight to a task before its list is read). */
    function Reads({ count }: { count?: boolean }) {
      useQuery({ ...flowQuery, enabled: !count });
      useQuery(flowCountQuery);
      return null;
    }
    const count = () => (queryClient.getQueryData(['flow', 'count']) as { count: number } | undefined)?.count;
    const ids = () => (queryClient.getQueryData(['flow']) as { task_ids: string[] } | undefined)?.task_ids;
    /** Opened from Needs you with both read, Approve pressed: resolves once it is sent, not yet taken. */
    const approving = async (only?: 'count') => {
      serveNeeds();
      const router = show(
        <>
          <Reads count={!!only} />
          <OnTask />
        </>,
        '/needs-you?view=all',
      );
      await waitFor(() => expect([ids(), count()]).toEqual([only ? undefined : ['t1', 't9'], 2]));
      await act(() => pressRow(router, '/tasks/p1/12/email'));
      fireEvent.click(await ready(await decision()));
      await waitFor(() => expect(sent.at(-1)?.url).toBe('/api/v2/tasks/t1/asks/r1/ok'));
      expect([ids(), count()]).toEqual([only ? undefined : ['t9'], 1]); // out at once
      return router;
    };
    const taken = async (router: Parameters<typeof was>[0]) => {
      take();
      await waitFor(() => expect(was(router).pathname).not.toMatch(/^\/tasks\/p1\/12/));
      await act(async () => {});
    };
    const readAgain = (key: string[]) => act(() => void queryClient.refetchQueries({ queryKey: key, exact: true }));

    it('once taken, reads the list once and the count once; a read landing while it was sent never brings the row back @approvals', async () => {
      const router = await approving();
      readAgain(['flow']); // the five-minute read lands before the server took the answer: the row is back
      await waitFor(() => expect(ids()).toEqual(['t1', 't9']));
      reads.list = reads.count = 0;
      await taken(router);
      await waitFor(() => expect([ids(), count()]).toEqual([['t9'], 1]));
      expect(reads).toEqual({ list: 1, count: 1 });
    });

    it('with no list read, the count is read again once taken, once @approvals', async () => {
      const router = await approving('count');
      told = 4; // more came in meanwhile: the badge says what the server counts now
      reads.list = reads.count = 0;
      take();
      await waitFor(() => expect(was(router).pathname).not.toMatch(/^\/tasks\/p1\/12/));
      await waitFor(() => expect(count()).toBe(4));
      expect(reads).toEqual({ list: 0, count: 1 });
    });

    it('an answer never taken, with Needs you not to be read again, leaves the task listed and the count as it was @approvals', async () => {
      await approving();
      down = true;
      reads.list = reads.count = 0;
      await act(async () => take());
      await waitFor(() => expect(reads).toEqual({ list: 1, count: 1 })); // read again, and refused
      await act(async () => {});
      expect([ids(), count()]).toEqual([['t1', 't9'], 2]);
    });

    it('reads begun while it is sent, answering after it was taken, never bring the row or the count back @approvals', async () => {
      const router = await approving();
      let list!: (r: Reply) => void;
      let tally!: (r: Reply) => void;
      held.list = new Promise<Reply>((done) => (list = done));
      held.count = new Promise<Reply>((done) => (tally = done));
      readAgain(['flow']);
      readAgain(['flow', 'count']);
      await taken(router);
      // what the server said before it took the answer
      await act(async () => {
        open = true;
        list(listed());
        tally(counted());
        open = false;
      });
      await waitFor(() => expect([ids(), count()]).toEqual([['t9'], 1]));
    });
  });

  it('opened by a related task’s link on a task from Needs you, Approve leaves it open: Needs you’s next row does not open @approvals', async () => {
    approved();
    const router = show(<OnTask />, '/needs-you');
    await act(() => pressRow(router, '/tasks/p1/9'));
    // task 9's Related row, a link to task 12
    await act(() => router.navigate({ href: '/tasks/p1/12/email' }));
    noteList({ pipeline: NEEDS_YOU, open: '12', rows: [{ id: 't1', n: '12' }, { id: 't9', n: '13' }] });
    fireEvent.click(await ready(await decision()));
    expect(await screen.findByRole('button', { name: 'Undo' })).toBeTruthy();
    await act(async () => {});
    expect(openOf(router.state.location.search as Record<string, unknown>)?.task).toBe('12');
  });

  it('opened from a search hit, Approve goes on to the next search hit in that list @approvals', async () => {
    approved();
    const router = show(<OnTask />, '/needs-you');
    await act(() =>
      router.navigate({
        to: router.latestLocation.pathname,
        search: ((s: Record<string, unknown>) => withOpen(s, { task: '12', list: 'search:order', words: { tab: 'email' } })) as never,
      } as never),
    );
    noteList({ pipeline: 'search:order', open: '12', rows: [{ id: 't1', n: '12' }, { id: 't9', n: '13' }] });
    fireEvent.click(await ready(await decision()));
    await waitFor(() => expect(openOf(router.state.location.search as Record<string, unknown>)).toEqual({ task: '13', list: 'search:order', words: {} }));
    expect(openedFromList(router as unknown as Steps)).toBe(true);
  });

  it('a link to a task whose pipeline is retired opens over Tasks, Needs you beside it, never a board that is gone @approvals', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ id: 'p9', name: 'Ops', stages: [] }] as never);
    const at = (pathname: string) =>
      openCold({ location: { pathname, search: { chat: 'agent:lo' } }, context: { queryClient } }).catch((r: { options: { to: string; search: Record<string, unknown> } }) => r.options);
    expect(await at('/tasks/p1/12/email')).toMatchObject({ to: '/tasks', search: { chat: 'agent:lo', task: 12, 'task.tab': 'email' } });
    expect((await at('/tasks/p1/12')).search).not.toHaveProperty('list');
    // a pipeline still there: its board, its list beside the task
    expect(await at('/tasks/p9/12')).toMatchObject({ to: '/tasks/p9', search: { task: 12, list: 'p9' } });
  });

  it('a cold link to one of a task’s messages (`#msg-<id>`) keeps it as the task opens over its page', async () => {
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ id: 'p1', name: 'Legal', stages: [] }] as never);
    const at = (hash: string) =>
      openCold({ location: { pathname: '/tasks/p1/12', search: {}, hash }, context: { queryClient } }).catch((r: { options: { to: string; hash?: string } }) => r.options);
    expect(await at('msg-m42')).toMatchObject({ to: '/tasks/p1', hash: 'msg-m42' });
    expect(await at('notes')).not.toHaveProperty('hash');
  });

  it('Back closes the task: to the list it was opened from, else its board @approvals', async () => {
    const router = show(<OnTask />, '/needs-you?view=all');
    await act(() => router.navigate({ href: '/tasks/p1/12' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Back' }));
    await waitFor(() => expect(was(router).href).toBe('/needs-you?view=all'));
    expect(router.history.canGoBack()).toBe(false);
    cleanup();
    forgetPlaces();
    // a link opened straight to the task, or a reload: nothing behind it, so its board
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ id: 'p1', name: 'Legal', stages: [] }] as never);
    const direct = show(<OnTask />, '/tasks/p1/12');
    fireEvent.click(await screen.findByRole('button', { name: 'Back' }));
    await waitFor(() => expect(was(direct).pathname).toBe('/tasks/p1'));
  });

  it('Request changes is a message to the agent in its chat, and marks the request Changes asked @approvals', async () => {
    reply = (url, method) =>
      method === 'POST' && url.endsWith('/asks/r1/answer')
        ? { body: { task: task({ to_leave: [req({ shows: [], may: ['undo'], answer: { id: 'a2', value: 'no', by: 'human:me', at: '2026-11-19T10:14:00Z', note: 'Ask for a replacement' } })] }) } }
        : null;
    // an OK with nothing to read: Comments holds its decision
    shown = task({ to_leave: [req({ shows: [] })] });
    show(<TaskChat task="12" />, '/tasks/p1/12');
    const chat = await screen.findByRole('region', { name: 'Chat with Legal Owner' });
    expect(within(chat).getByRole('textbox', { name: 'Message Legal Owner' })).toBeTruthy();
    const box = await decision();
    fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
    const line = within(box).getByRole('textbox', { name: 'What should change?' });
    // one place to type: the chat's own box steps aside
    expect(within(chat).queryByRole('textbox', { name: 'Message Legal Owner' })).toBeNull();
    const send = within(box).getByRole('button', { name: 'Send' });
    expect(send).toHaveProperty('disabled', true);
    fireEvent.change(line, { target: { value: 'Ask for a replacement' } });
    fireEvent.click(send);
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r1/answer', body: { value: 'no', note: 'Ask for a replacement' } }));
    expect(await within(chat).findByText(/^Changes asked/)).toBeTruthy();
    // the server posts the note in the chat itself: the app adds no second copy
    expect(vi.mocked(sendMessage)).not.toHaveBeenCalled();
    expect(within(chat).queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(within(chat).getByRole('textbox', { name: 'Message Legal Owner' })).toBeTruthy();
  });
});

describe('Request changes in a task’s Comments', () => {
  it('aims the Comments box at the note, "↩ Legal Owner: changes to …", and its send is the request @approvals', async () => {
    reply = (url, method) =>
      method === 'POST' && url.endsWith('/asks/r1/answer')
        ? { body: { task: task({ to_leave: [req({ shows: [], may: ['undo'], answer: { id: 'a2', value: 'no', by: 'human:me', at: '2026-11-19T10:14:00Z', note: 'Shorter' } })] }) } }
        : null;
    shown = task({ to_leave: [req({ shows: [] })] });
    const aims: { a: Aim; send?: (text: string) => Promise<boolean> }[] = [];
    show(
      <AimContext value={(a, send) => aims.push({ a, send })}>
        <TaskChat task="12" />
      </AimContext>,
      '/tasks/p1/12',
    );
    const chat = await screen.findByRole('region', { name: 'Chat with Legal Owner' });
    const box = await decision();
    fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
    // no second field in the card, and the box stays: it holds the note
    expect(within(box).queryByRole('textbox', { name: 'What should change?' })).toBeNull();
    expect(within(chat).getByRole('textbox', { name: 'Message Legal Owner' })).toBeTruthy();
    // pinned to this approval as shown (its visit), so a restored draft asks on this one and no newer one
    expect(aims.map(({ a }) => a)).toEqual([
      { key: 'changes:r1', who: 'bot:lo', words: expect.stringMatching(/^changes to /), label: 'What should change?', changes: { requirement: 'r1', pin: expect.any(String) } },
    ]);
    let taken = false;
    await act(async () => void (taken = await aims[0]!.send!('Shorter')));
    expect(taken).toBe(true);
    expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r1/answer', body: { value: 'no', note: 'Shorter' } });
    expect(await within(chat).findByText(/^Changes asked/)).toBeTruthy();
    expect(vi.mocked(sendMessage)).not.toHaveBeenCalled();
  });
});

describe('Close and Snooze beside Approve', () => {
  // A stage's own OK on a spec page, waiting on the person, who may close the task (a mover).
  const page = { file_id: 'f9', version: 2, ref: 'page:f9@2' };
  const specTask = (more: Partial<TaskData> = {}) =>
    task({ title: 'Search by task number', visit_id: 'v4', to_leave: [req({ kind: 'page', shows: [], line: 'OK the spec', page } as Partial<TaskRequirement>)], ...more } as Partial<TaskData>);
  const quietReads = (url: string) => (url.endsWith('/oks/r1') ? { status: 404, body: { error: { code: 'not_found' } } } : null);
  // a snooze is the person's Inbox mark, at the version their Inbox's Tasks lane shows
  const snoozing = (url: string, method: string) =>
    method === 'GET' && url.includes('/api/v2/inbox?')
      ? { body: { items: [{ item_ref: 'ask:v4:r1', item_version: 'iv1' }], next_cursor: null } }
      : method === 'PUT' && url.endsWith('/api/v2/inbox/marks')
        ? { body: { item_ref: 'ask:v4:r1' } }
        : quietReads(url);

  it('Close with an empty note closes the task, answers nothing and offers Undo, which gives back the visit it closed @approvals', async () => {
    shown = specTask();
    reply = (url, method) => (method === 'POST' && url.endsWith('/move') ? { body: { task: specTask({ status: sent.at(-1)?.body.to === 'reopen' ? 'open' : 'closed' }) } } : quietReads(url));
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    const box = await decision();
    fireEvent.click(await within(box).findByRole('button', { name: 'Close' }));
    expect(within(box).getByRole('textbox', { name: 'Why close? (optional)' })).toBeTruthy();
    fireEvent.click(within(box).getByRole('button', { name: 'Close task' }));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/move', body: { to: 'closed' } }));
    // no send-back: the owner is not asked to rewrite it
    expect(sent.some((x) => x.url.includes('/asks/'))).toBe(false);
    fireEvent.click(await screen.findByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(sent.at(-1)?.body).toMatchObject({ to: 'reopen', undo: true }));
  });

  it('Close carries the note the person typed @approvals', async () => {
    shown = specTask();
    reply = (url, method) => (method === 'POST' && url.endsWith('/move') ? { body: { task: specTask({ status: 'closed' }) } } : quietReads(url));
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    const box = await decision();
    fireEvent.click(await within(box).findByRole('button', { name: 'Close' }));
    fireEvent.change(within(box).getByRole('textbox', { name: 'Why close? (optional)' }), { target: { value: '  Not needed any more ' } });
    fireEvent.click(within(box).getByRole('button', { name: 'Close task' }));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/move', body: { to: 'closed', why: 'Not needed any more' } }));
  });

  it('Snooze › Tomorrow snoozes this one ask for the person until the start of tomorrow, and leaves the task alone @approvals', async () => {
    shown = specTask();
    reply = snoozing;
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    const box = await decision();
    fireEvent.click(within(box).getByRole('button', { name: 'Snooze' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Tomorrow' }));
    const tomorrow = new Date();
    tomorrow.setHours(0, 0, 0, 0);
    tomorrow.setDate(tomorrow.getDate() + 1);
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/inbox/marks', body: { item_ref: 'ask:v4:r1', state: 'snoozed', until: tomorrow.toISOString(), expected_version: 'iv1' } }));
    expect(sent).toHaveLength(1);
    expect(await screen.findByText(/^Snoozed until tomorrow/)).toBeTruthy();
  });

  it('shows the server’s reason when snoozing fails @approvals', async () => {
    shown = specTask();
    reply = (url, method) => method === 'PUT' && url.endsWith('/inbox/marks')
      ? { status: 409, body: { error: { code: 'item_changed', detail: 'The ask already changed.' } } }
      : snoozing(url, method);
    show(<TaskPage task="12" tab="file" />, '/tasks/p1/12/file');
    const box = await decision();
    fireEvent.click(within(box).getByRole('button', { name: 'Snooze' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Tomorrow' }));
    expect(await within(box).findByText('The ask already changed.')).toBeTruthy();
  });

  it('a rule’s OK has no Close, and Snooze stays @approvals', async () => {
    const subject = 'rule:o7';
    // one the server lets close the task; the rule here is incomplete, so Approve stays off
    shown = { ...task({ visit_id: 'v4', to_leave: [req({ shows: [subject] })] } as Partial<TaskData>), children: [], can_close: true, mover: true };
    reply = (url) => (url.endsWith('/api/v2/oks/r1') ? { body: { requirement_id: 'r1', subject, content: {}, shown_hash: 'h-bound', standing: 'waiting', task_id: 't1' } } : null);
    show(<Answer t={shown} r={shown.to_leave?.[0] as TaskRequirement} />, '/tasks/p1/12');
    expect(await screen.findByRole('button', { name: 'Snooze' })).toBeTruthy();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(screen.queryByRole('button', { name: 'Close' })).toBeNull();
  });

  // Whole and ready to approve, so only the kind of OK keeps Close away: a letter's grant, and an email read on its own path.
  it.each(['letter:l1', 'email:s1'])('an OK bound to one thing (%s) has no Close once Approve is ready, and Snooze stays @approvals', async (subject) => {
    shown = { ...task({ visit_id: 'v4', to_leave: [req({ shows: [subject] })] } as Partial<TaskData>), children: [], can_close: true, mover: true };
    reply = (url) =>
      url.endsWith('/api/v2/oks/r1') && subject.startsWith('letter:')
        ? { body: { requirement_id: 'r1', subject, content: { to: 'Dana Ruiz' }, shown_hash: 'h-bound', standing: 'waiting', task_id: 't1' } }
        : null;
    show(<Answer t={shown} r={shown.to_leave?.[0] as TaskRequirement} />, '/tasks/p1/12');
    expect(await screen.findByRole('button', { name: 'Snooze' })).toBeTruthy();
    await ready(document.body);
    expect(screen.queryByRole('button', { name: 'Close' })).toBeNull();
  });

  it('a task the server would not let the person close has no Close, and Snooze stays @approvals', async () => {
    reply = quietReads;
    const t = { ...specTask(), children: [], can_close: false, mover: true } as TaskData;
    show(<Answer t={t} r={t.to_leave?.[0] as TaskRequirement} />, '/tasks/p1/12');
    expect(await screen.findByRole('button', { name: 'Snooze' })).toBeTruthy();
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(screen.queryByRole('button', { name: 'Close' })).toBeNull();
  });

  it('whoever the server lets close it sees Close, a pipeline’s manager who moves no tasks included @approvals', async () => {
    reply = quietReads;
    const t = { ...specTask({ requester_id: 'bot:po' } as Partial<TaskData>), children: [], can_close: true, mover: false } as TaskData;
    show(<Answer t={t} r={t.to_leave?.[0] as TaskRequirement} />, '/tasks/p1/12');
    expect(await screen.findByRole('button', { name: 'Close' })).toBeTruthy();
  });
});

describe('a rule to add', () => {
  const bound = {
    rule: 'o7',
    version: 2,
    text: 'Refunds over $100 go to Ben first.',
    who: { everyone: false, all_bots: false, groups: [], bots: [{ id: 'ops', name: 'Ops' }], people: [] },
    with: { groups: [], bots: [], people: [{ id: 'ben', name: 'Ben' }] },
    where: [],
    if_broken: 'escalate',
    reviewer: { id: 'ben', name: 'Ben' },
    exact_check: { kind: 'max_usd', action: 'refund', field: 'amount_usd', max_usd: 100 },
  };
  const ruleTask = () => task({ title: 'Make this a rule: refunds', to_leave: [req({ line: 'Approve this rule', shows: ['rule:o7'] })] });

  it('shows the bound rule and every field that enforces it, and Approve sends what was shown @approvals', async () => {
    shown = ruleTask();
    reply = (url) => (url.endsWith('/api/v2/oks/r1') ? { body: { requirement_id: 'r1', subject: 'rule:o7', content: bound, shown_hash: 'h-rule', standing: 'waiting' } } : null);
    show(<TaskChat task="12" />, '/tasks/p1/12');
    const box = await decision();
    expect(await within(box).findByText('Refunds over $100 go to Ben first.')).toBeTruthy();
    const facts = [...within(box).getByRole('group', { name: 'The rule' }).querySelectorAll('.fact')].map((f) => [f.firstElementChild?.textContent, f.lastElementChild?.textContent]);
    expect(facts).toEqual([
      ['Who', 'Ops'],
      ['With', 'Ben'],
      ['Where', 'Everywhere'],
      ['If broken', 'Ask first'],
      ['Ask', 'Ben'],
      ['Checked exactly', 'refund: amount_usd at most $100'],
    ]);
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)?.url).toBe('/api/v2/tasks/t1/asks/r1/ok'));
    expect(sent.at(-1)?.body).toMatchObject({ shown_hash: 'h-rule' });
  });

  it('keeps Approve off while a field that enforces the rule is missing from what is shown @approvals', async () => {
    shown = ruleTask();
    const { with: _w, ...partial } = bound;
    reply = (url) => (url.endsWith('/api/v2/oks/r1') ? { body: { requirement_id: 'r1', subject: 'rule:o7', content: partial, shown_hash: 'h-rule', standing: 'waiting' } } : null);
    show(<TaskChat task="12" />, '/tasks/p1/12');
    const box = await decision();
    expect(await within(box).findByText('Part of it did not load')).toBeTruthy();
    expect(within(box).getByRole('button', { name: 'Approve' })).toHaveProperty('disabled', true);
  });
});

describe('an outbound action', () => {
  const frozen = { channel: 'jira', operation: 'comment', destination: 'HM-12', payload: { body: 'Released in v1.2.\n\nThanks!', site: 'acme.atlassian.net' } };
  const actionTask = () => task({ title: 'Comment on HM-12', to_leave: [req({ line: 'Send this jira comment?', shows: ['outbound:a1'] })] });
  const ok = (content: unknown) => (url: string) =>
    url.endsWith('/api/v2/oks/r1') ? { body: { requirement_id: 'r1', subject: 'outbound:a1', content, shown_hash: 'h-action', standing: 'waiting' } } : null;

  it('shows the frozen action and its words, and Approve sends what was shown @approvals', async () => {
    shown = actionTask();
    reply = ok(frozen);
    show(<TaskChat task="12" />, '/tasks/p1/12');
    const box = await decision();
    const facts = await within(box).findByRole('group', { name: 'The action' });
    const pairs = [...facts.querySelectorAll('.fact')].map((f) => [f.firstElementChild?.textContent, f.lastElementChild?.textContent]);
    expect(pairs).toEqual([
      ['Channel', 'jira'],
      ['Action', 'comment'],
      ['Where', 'acme.atlassian.net HM-12'],
      ['Text', 'Released in v1.2.\n\nThanks!'],
    ]);
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)?.url).toBe('/api/v2/tasks/t1/asks/r1/ok'));
    expect(sent.at(-1)?.body).toMatchObject({ shown_hash: 'h-action' });
  });

  it('keeps Approve off until the action has loaded whole @approvals', async () => {
    shown = actionTask();
    const { payload: _p, ...partial } = frozen;
    reply = ok(partial);
    show(<TaskChat task="12" />, '/tasks/p1/12');
    const box = await decision();
    expect(await within(box).findByText('Part of it did not load')).toBeTruthy();
    expect(within(box).getByRole('button', { name: 'Approve' })).toHaveProperty('disabled', true);
    expect(within(box).queryByRole('group', { name: 'The action' })).toBeNull();
  });

  it('keeps Approve off when the action has no preview at all @approvals', async () => {
    shown = actionTask();
    reply = (url) => (url.endsWith('/api/v2/oks/r1') ? { status: 404, body: { error: { code: 'not_found' } } } : null);
    show(<TaskChat task="12" />, '/tasks/p1/12');
    const box = await decision();
    expect(await within(box).findByText(/^Part of it (did not|didn't) load/)).toBeTruthy();
    expect(within(box).getByRole('button', { name: 'Approve' })).toHaveProperty('disabled', true);
  });
});

describe('an email waiting to send', () => {
  const titled = 'Send: Re: Notice of claim → Dana Ruiz <dana@example.test> +1';

  it.each([
    // a refusal: a server's failure is read again by itself once the stream is back, without Try again
    { problem: 'is refused', response: { status: 409, body: { error: { code: 'refused', detail: 'Refused' } } }, line: "Part of it didn't load · request refused" },
    { problem: 'is incomplete', response: { body: { ...mail, body: '', preview_complete: false, shown_hash: null } }, line: 'Part of it did not load' },
  ])('offers a retry when the email preview $problem @approvals', async ({ response, line }) => {
    shown = task({ title: titled });
    let busy = true;
    reply = (url) => (busy && url.endsWith('/api/v2/email/sends/s1') ? response : null);
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    const box = await decision();
    expect(await within(box).findByText(line)).toBeTruthy();
    expect(within(box).getByText('Email to Dana Ruiz')).toBeTruthy();
    expect(within(box).queryByText('Sends now')).toBeNull();
    expect(within(box).getByRole('button', { name: 'Approve' })).toHaveProperty('disabled', true);
    busy = false;
    fireEvent.click(within(box).getByRole('button', { name: 'Try again' }));
    await ready(box);
    expect(within(box).getByText('Sends now')).toBeTruthy();
    expect(within(box).queryByText(line)).toBeNull();
  });

  it('a refused decision stays with its email, never shown with another thing @approvals', async () => {
    const notes = { file_id: 'd1', name: 'Notes', kind: 'markdown', version: 1 };
    shown = task({ documents: [notes] as never });
    let refuse!: () => void;
    reply = (url, method) =>
      method === 'POST' && url.endsWith('/asks/r1/ok')
        ? new Promise<Reply>((done) => (refuse = () => done({ status: 422, body: { error: { code: 'ok_refused', detail: 'This OK is no longer asked.' } } })))
        : null;
    const router = show(<Modal />, '/tasks/p1/12/email');
    const box = await footer('Email');
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)?.url).toBe('/api/v2/tasks/t1/asks/r1/ok'));
    // while it is sent, the task says the OK is no longer asked; then the server refuses it
    shown = task({ documents: [notes] as never, to_leave: [req({ met: true, may: [] })] });
    await act(() => queryClient.invalidateQueries({ queryKey: keys.tasks.detail('t1') }));
    await act(async () => refuse());
    expect(await within(box).findByText('This OK is no longer asked.')).toBeTruthy(); // held on its email, to say why
    await act(() => router.navigate({ to: '/tasks/p1/12/notes' as never }));
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/p1/12/notes'));
    expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull();
  });

  it('keeps Approve off for a stage’s own OK whose email did not load @approvals', async () => {
    shown = task({ title: titled });
    reply = (url) =>
      url.endsWith('/api/v2/oks/r1')
        ? { status: 404, body: { error: { code: 'not_found', detail: 'No such OK' } } }
        : url.endsWith('/api/v2/email/sends/s1')
          ? { body: { ...mail, body: '', preview_complete: false, shown_hash: null } }
          : null;
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    const box = await decision();
    expect(await within(box).findByText(/^Part of it (did not|didn't) load/)).toBeTruthy();
    expect(within(box).getByRole('button', { name: 'Approve' })).toHaveProperty('disabled', true);
  });
});

describe('what the person needs beside the email', () => {
  const withMail = (more: Record<string, unknown>, send: Record<string, unknown> = {}) => {
    const body = { ...mail, ...more, send: { ...mail.send, ...send } };
    return (url: string) => (url.endsWith('/api/v2/email/sends/s1') ? { body } : null);
  };

  it('shows the letter it carries under the message, without a press; the other files stay cards @approvals', async () => {
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:letter') }));
    const files = [
      { part: 1, name: 'photo.jpg', size: 2048, type: 'image/jpeg' },
      { part: 2, name: 'letter.pdf', size: 4096, type: 'application/pdf' },
      { part: 3, name: 'exhibit.pdf', size: 8192, type: 'application/pdf' },
    ];
    reply = withMail({}, { attachments: files });
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    const letter = await screen.findByRole('group', { name: 'letter.pdf' });
    // PDF.js draws the letter (library/PdfView): its place is under the message, before any press
    await waitFor(() => expect(letter.querySelector('.fv-pdf, .fv-none')).toBeTruthy());
    expect(screen.queryByRole('group', { name: 'exhibit.pdf' })).toBeNull();
    for (const name of ['photo.jpg', 'letter.pdf', 'exhibit.pdf']) expect(screen.getByRole('link', { name: new RegExp(name.replace('.', '\\.')) })).toBeTruthy();
  });

  it('when the email it answers cannot be read here, shows nothing of it @approvals', async () => {
    const mailRead = withMail({}, { reply_to_id: 'm1' });
    reply = (url) => (url.includes('/api/v2/mail/messages/') ? { status: 403, body: { error: { code: 'forbidden', detail: 'No access to this mailbox' } } } : mailRead(url));
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    await screen.findByText('Dear Ms. Ruiz, our response is attached.');
    await waitFor(() => expect(sent).toEqual([]));
    expect(screen.queryByRole('region', { name: 'In reply to' })).toBeNull();
    expect(screen.queryByText(/No access/)).toBeNull();
  });
});

describe('the decision sits at the foot of what it decides', () => {
  const foot = () => document.querySelector('.tv-preview-foot') as HTMLElement;

  it('under the email, and under an attachment opened over it @approvals', async () => {
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    await screen.findByText('Dear Ms. Ruiz, our response is attached.');
    expect(within(foot()).getByRole('region', { name: 'The decision' })).toBeTruthy();
    fireEvent.click(screen.getByRole('link', { name: /letter\.pdf/ }));
    expect(await screen.findByRole('link', { name: 'Back to the email' })).toBeTruthy();
    expect(within(foot()).getByRole('region', { name: 'The decision' })).toBeTruthy();
  });

  it('an old link to the Chat tab, on a computer: one chat, the email as Review › and what has nothing to read decided over its box @approvals', async () => {
    shown = task({ to_leave: [req(), req({ requirement_id: 'r2', shows: [], line: 'Check the brief?' })] });
    const router = show(<Modal />, '/tasks/p1/12/chat');
    const chat = await screen.findByRole('region', { name: 'Chat with Legal Owner' });
    const box = await within(chat).findByRole('region', { name: 'The decision' });
    expect(await within(box).findByText('Check the brief?')).toBeTruthy();
    expect(within(chat).getByRole('button', { name: 'Review ›' })).toBeTruthy();
    // the email opens only from Review ›: the address stays the chat's
    expect(screen.queryByText('Dear Ms. Ruiz, our response is attached.')).toBeNull();
    expect(was(router).pathname).toBe('/tasks/p1/12/chat');
    expect(screen.getAllByRole('region', { name: 'Chat with Legal Owner' })).toHaveLength(1);
  });
});

describe('the matter shows the email that waits on the person', () => {
  const matter = (more: Partial<TaskData> = {}) =>
    task({ id: 't5', number: 40, title: 'Late-delivery claim: Dana Ruiz', pipeline_id: 'p9', to_leave: [], ...more });
  const sub = task({ id: 't1', number: 12, title: 'Send: Re: Notice of claim → dana@example.test', pipeline_id: 'general' });
  const serve = (m: TaskData, children: unknown[], state = 'waiting_approval') => {
    reply = (url) => {
      if (url.includes('/api/v2/tasks/%2340') || url.endsWith('/api/v2/tasks/t5')) return { body: { task: m, runs: [], children, can_comment: true, mover: true } };
      if (url.endsWith('/api/v2/tasks/t1')) return { body: { task: { ...sub, email_send: { id: 's1', state } }, runs: [], children: [], parent: { id: 't5', title: m.title, label: null, step: null } } };
      if (url.endsWith('/api/v2/email/sends/s1')) return { body: { ...mail, send: { ...mail.send, state } } };
      return null;
    };
  };

  it('Review › opens the email: its brief, then the email, then the decision of its "Send:" sub-task, Approve bound to what was shown @approvals', async () => {
    serve(matter({ note: 'Dana Ruiz wants a refund for a late delivery.' } as Partial<TaskData>), [{ id: 't1', title: sub.title, status: 'open', owner_id: 'bot:lo' }]);
    const router = show(<Modal n="40" />, '/tasks/p9/40');
    fireEvent.click(within(await screen.findByRole('region', { name: 'Waits on you' })).getByRole('button', { name: 'Review ›' }));
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/p9/40/email'));
    const brief = await screen.findByRole('region', { name: 'Brief' });
    const box = await footer('Email');
    expect(await screen.findByText('Dear Ms. Ruiz, our response is attached.')).toBeTruthy();
    expect(within(brief).getByText('Dana Ruiz wants a refund for a late delivery.')).toBeTruthy();
    expect(within(box).getByText('Email to Dana Ruiz')).toBeTruthy();
    expect(within(box).getByText('Sends now')).toBeTruthy();
    fireEvent.click(await ready(box));
    await waitFor(() => expect(sent.at(-1)).toEqual({ url: '/api/v2/tasks/t1/asks/r1/ok', body: { shown_hash: 'h-mail' } }));
  });

  it('in Comments, where the email is not on screen, only points to it: no Approve, Review › opens the email @approvals', async () => {
    const deadlines = { file_id: 'd1', name: 'Deadlines', kind: 'markdown', version: 1 };
    serve(matter({ documents: [deadlines], relations: { depends_on: [{ id: 't1', title: sub.title, status: 'open', owner_id: 'bot:lo', direction: 'out' }] } } as unknown as Partial<TaskData>), []);
    const router = show(<Modal n="40" />, '/tasks/p9/40');
    const pointer = await screen.findByRole('region', { name: 'Waits on you' });
    // named from the OK task's title: its preview is never read off the Email tab
    expect(await within(pointer).findByText('Email to dana@example.test')).toBeTruthy();
    // one label on the bar: the dot says it waits on you to a screen reader, no second line drawn over the name
    expect(within(pointer).queryByText(/waits on you/i)).toBeNull();
    expect(within(pointer).getByRole('img', { name: 'Waits on you' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Request changes' })).toBeNull();
    expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull();
    fireEvent.click(within(pointer).getByRole('button', { name: 'Review ›' }));
    // the email's preview, its decision at the foot (the test above)
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/p9/40/email'));
    expect(sent).toEqual([]);
  });

  it('in an agent’s chat an email’s ask, named by the address, is one Review › row: no second Approve card beside the email @approvals', async () => {
    serve(matter(), []);
    show(<ChatDecision t={{ ...sub, children: [], email_send: { id: 's1', state: 'waiting_approval' } } as unknown as TaskData} onAsking={() => {}} />, '/tasks/general/12/chat?ask=r1');
    expect(await screen.findByRole('button', { name: 'Review ›' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(screen.queryByRole('region', { name: 'The decision' })).toBeNull();
  });

  it('a PDF in its preview still offers Sign while an email waits on the person @approvals', async () => {
    const at = { n: 1, by: 'bot:lo', created_at: '2026-11-01T10:00:00Z', mime: 'application/pdf', size: 2048, url: '/api/v2/files/pdf1?v=1', answers: [], ask: null };
    const pdf = { id: 'pdf1', name: 'declaration.pdf', title: 'declaration.pdf', mime: 'application/pdf', archived: false, current_version: 1, links: [], writers: [], versions: [at] };
    serve(matter({ relations: { depends_on: [{ id: 't1', title: sub.title, status: 'open', owner_id: 'bot:lo', direction: 'out' }] } } as unknown as Partial<TaskData>), []);
    const inner = reply;
    reply = (url, method) => (url.endsWith('/api/v2/tasks/t5/files?all=true') ? { body: { files: [pdf] } } : inner(url, method));
    show(<TaskPage task="40" tab="declaration-pdf" />, '/tasks/p9/40/declaration-pdf');
    expect(await screen.findByRole('region', { name: 'declaration.pdf' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Sign' })).toBeTruthy();
    expect(sent).toEqual([]);
  });

  it('shows nothing once the email is no longer to go out, or with no OK hung on it @approvals', async () => {
    serve(matter(), [{ id: 't1', title: sub.title, status: 'open', owner_id: 'bot:lo' }], 'canceled');
    show(<TaskPage task="40" />, '/tasks/p9/40');
    await waitFor(() => expect(queryClient.getQueryData(keys.tasks.detail('t1'))).toBeTruthy());
    await act(async () => {});
    expect(document.querySelector('.tv-waits')).toBeNull();
    expect(queryClient.getQueryData([...keys.tasks.detail('t1'), 'email', 's1'])).toBeUndefined();
    expect(sent).toEqual([]);
  });
});

describe('a matter that waits on its "Send:" sub-task’s ask answers the sub-task', () => {
  // The shape of a real case: the matter asks nothing itself (a page, its links done, its owner done); its turn is the
  // Send sub-task, whose OK of the email is the ask. A second, plain sub-task sits beside it.
  const rid = '47dfc023';
  const ask = req({ requirement_id: rid, may: ['ok', 'no', 'give', 'withdraw'] });
  const ownerDone = req({ requirement_id: 'rdone', kind: 'owner_done', line: 'Done', may: ['done', 'give'], shows: [], asked_by: null });
  const send = (asked: TaskRequirement = ask) =>
    task({ id: 'b78be168', number: 36462, title: 'Send: Re: Notice of claim → dana@example.test', pipeline_id: 'legal-responses', to_leave: [ownerDone, asked] });
  const matter = task({
    id: '19ca7418',
    number: 36461,
    title: 'Flores: reply email',
    pipeline_id: 'legal-responses',
    documents: [{ file_id: 'd1', name: 'Review page', kind: 'markdown', version: 1 }],
    to_leave: [
      req({ requirement_id: 'rpage', kind: 'page', line: 'Review page', may: [], shows: [], asked_by: null }),
      req({ requirement_id: 'rlinked', kind: 'linked_done', line: 'Linked tasks done', met: true, may: [], shows: [], asked_by: null }),
      req({ requirement_id: 'rowner', kind: 'owner_done', line: 'Done', may: ['done', 'give'], shows: [], asked_by: null }),
    ],
    turn: { state: 'tasks', who: 'b78be168', line: 'Send: Re: Notice of claim → dana@example.test', requirement_id: 'rpage', ask: false },
  } as unknown as Partial<TaskData>);
  const children = [
    { id: 'b78be168', title: 'Send: Re: Notice of claim → dana@example.test', status: 'open', owner_id: 'bot:lo' },
    { id: 'c0ffee00', title: 'Review the reply', status: 'open', owner_id: 'bot:lo' },
  ];
  const serve = (post: (url: string) => Reply | Promise<Reply> | null) => {
    reply = (url, method) => {
      if (method === 'POST') return post(url);
      if (url.includes('/api/v2/tasks/%2336461') || url.endsWith('/api/v2/tasks/19ca7418')) return { body: { task: matter, runs: [], children, can_comment: true, mover: true } };
      if (url.endsWith('/api/v2/tasks/b78be168')) return { body: { task: send(), runs: [], children: [], parent: { id: '19ca7418', title: matter.title, label: null, step: null } } };
      if (url.endsWith(`/api/v2/oks/${rid}`)) return { body: { requirement_id: rid, subject: 'email_send:s1', content: {}, shown_hash: 'h-grant', standing: 'waiting', task_id: 'b78be168' } };
      return null;
    };
  };
  const open = () => show(<TaskPage task="36461" tab="email" />, '/tasks/legal-responses/36461/email');

  it('Approve answers the sub-task’s ask with the hash of the email as shown, and says so @approvals', async () => {
    const answered = send(req({ requirement_id: rid, met: true, may: ['undo'], answer: { id: 'a7', value: 'ok', by: 'human:me', at: '2026-11-19T10:00:00Z', note: null } } as Partial<TaskRequirement>));
    serve((url) => (url.endsWith(`/asks/${rid}/ok`) ? { body: { task: answered } } : null));
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ id: 'legal-responses', name: 'Legal responses', stages: [] }] as never);
    const router = open();
    fireEvent.click(await ready(await decision()));
    await waitFor(() => expect(sent).toEqual([{ url: `/api/v2/tasks/b78be168/asks/${rid}/ok`, body: { shown_hash: 'h-mail' } }]));
    await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Sending to dana@example.test'));
    expect(screen.getByRole('button', { name: 'Undo' })).toBeTruthy();
    // nothing else on it waits on the person, but it was opened from a link, not a list: it stays open
    await act(async () => {});
    expect(was(router).pathname).toMatch(/^\/tasks\/legal-responses\/36461(\/|$)/);
  });

  it('opened from a board, Approve leaves the task open once nothing on it waits, Undo offered @approvals', async () => {
    const answered = send(req({ requirement_id: rid, met: true, may: ['undo'], answer: { id: 'a7', value: 'ok', by: 'human:me', at: '2026-11-19T10:00:00Z', note: null } } as Partial<TaskRequirement>));
    serve((url) => (url.endsWith(`/asks/${rid}/ok`) ? { body: { task: answered } } : null));
    const router = show(<Modal n="36461" />, '/tasks/legal-responses?owner=bot%3Alo');
    await act(() => router.navigate({ href: '/tasks/legal-responses/36461/email' }));
    fireEvent.click(await ready(await decision()));
    // the email's own toast follows it through its undo window
    await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Sending to dana@example.test'));
    expect(screen.getByRole('button', { name: 'Undo' })).toBeTruthy();
    await act(async () => {});
    expect(was(router).pathname).toMatch(/^\/tasks\/legal-responses\/36461(\/|$)/);
  });

  it('when something else on the task still waits, Approve stays on it and opens that ask @approvals', async () => {
    const page = req({ requirement_id: 'rpage', kind: 'page', line: 'Review page', shows: [], approval: { document: 'Review page', file_id: 'd1', version: 1, visit_id: 'v1', unchecked: false } } as Partial<TaskRequirement>);
    const asking = { ...matter, to_leave: [page, ...(matter.to_leave ?? []).slice(1)] } as TaskData;
    const answered = send(req({ requirement_id: rid, met: true, may: ['undo'], answer: { id: 'a7', value: 'ok', by: 'human:me', at: '2026-11-19T10:00:00Z', note: null } } as Partial<TaskRequirement>));
    serve((url) => (url.endsWith(`/asks/${rid}/ok`) ? { body: { task: answered } } : null));
    const own = reply;
    reply = (url, method) => (method === 'GET' && (url.includes('/api/v2/tasks/%2336461') || url.endsWith('/api/v2/tasks/19ca7418')) ? { body: { task: asking, runs: [], children, can_comment: true, mover: true } } : own(url, method));
    const router = show(<Modal n="36461" />, '/tasks/legal-responses');
    await act(() => router.navigate({ href: '/tasks/legal-responses/36461/email' }));
    // two asks: the email's (over the email) and the matter's own page
    const box = await waitFor(() => {
      const found = screen.getAllByRole('region', { name: 'The decision' }).find((b) => within(b).queryByText('Email to Dana Ruiz'));
      expect(found).toBeTruthy();
      return found as HTMLElement;
    });
    fireEvent.click(await ready(box));
    await waitFor(() => expect(was(router).pathname).toBe('/tasks/legal-responses/36461/review-page'));
    // the email's own toast follows it through its undo window
    await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Sending to dana@example.test'));
  });

  describe('opened beside its pipeline’s list', () => {
    const row = (id: string, n: number): ListRow => ({ id, n: String(n) });
    const answered = () => send(req({ requirement_id: rid, met: true, may: ['undo'], answer: { id: 'a7', value: 'ok', by: 'human:me', at: '2026-11-19T10:00:00Z', note: null } } as Partial<TaskRequirement>));
    const changesAsked = (note = 'Shorter') =>
      send(req({ requirement_id: rid, may: ['undo'], answer: { id: 'a8', value: 'no', by: 'human:me', at: '2026-11-19T10:14:00Z', note } } as Partial<TaskRequirement>));
    // as the shell's list does: its rows in the order drawn (`earlier`, then `rows`), again as an answer moves them
    // (`then`, once it is taken); opened by a press on its board's card
    const approveBeside = async (rows: ListRow[], then?: ListRow[], earlier?: ListRow[]) => {
      serve((url) => (url.endsWith(`/asks/${rid}/ok`) ? (then && noteList({ pipeline: 'legal-responses', open: '36461', rows: then }), { body: { task: answered() } }) : null));
      const router = show(<Modal n="36461" />, '/tasks/legal-responses?owner=bot%3Alo');
      await act(() => pressCard(router, '/tasks/legal-responses/36461/email', 'legal-responses'));
      if (earlier) noteList({ pipeline: 'legal-responses', open: '36461', rows: earlier });
      noteList({ pipeline: 'legal-responses', open: '36461', rows });
      fireEvent.click(await ready(await decision()));
      return router;
    };

    it('Approve on its last ask opens the row below it in the pipeline list even if the task moves, keeping the list and board filters @approvals', async () => {
      const router = await approveBeside(
        [row('a1', 36450), row('19ca7418', 36461), row('a2', 36470), row('a3', 36480)],
        [row('a1', 36450), row('a2', 36470), row('a3', 36480), row('19ca7418', 36461)],
      );
      await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Sending to dana@example.test'));
      await waitFor(() => expect(was(router).pathname).toBe('/tasks/legal-responses/36470'));
      expect(openOf(router.state.location.search as Record<string, unknown>)).toEqual({ task: '36470', list: 'legal-responses', words: {} });
      expect(was(router).search).toMatchObject({ owner: 'bot:lo' });
      expect(openedFromList(router as unknown as Steps)).toBe(true);
      expect((router.state.location.state as unknown as Record<string, unknown>)[OVER_PAGE]).toBe(true);
      // one Back still closes straight back to the board with its filters intact
      closeTask(router as unknown as Steps);
      await router.load();
      expect(router.state.location.pathname).toBe('/tasks/legal-responses');
      expect(router.state.location.search).toEqual({ owner: 'bot:lo' });
    });

    it('Request changes (inline) opens the row below it in the pipeline list once sent, keeping the list and board filters @approvals', async () => {
      serve((url) =>
        url.endsWith(`/asks/${rid}/answer`)
          ? (noteList({ pipeline: 'legal-responses', open: '36461', rows: [row('a2', 36470), row('a3', 36480)] }), { body: { task: changesAsked('Shorter') } })
          : null,
      );
      const router = show(<Modal n="36461" />, '/tasks/legal-responses?owner=bot%3Alo');
      await act(() => pressCard(router, '/tasks/legal-responses/36461/email', 'legal-responses'));
      noteList({ pipeline: 'legal-responses', open: '36461', rows: [row('19ca7418', 36461), row('a2', 36470), row('a3', 36480)] });
      const box = await decision();
      fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
      fireEvent.change(within(box).getByRole('textbox', { name: 'What should change?' }), { target: { value: 'Shorter' } });
      fireEvent.click(within(box).getByRole('button', { name: 'Send' }));
      await waitFor(() => expect(sent).toEqual([{ url: `/api/v2/tasks/b78be168/asks/${rid}/answer`, body: { value: 'no', note: 'Shorter' } }]));
      await waitFor(() => expect(was(router).pathname).toBe('/tasks/legal-responses/36470'));
      expect(openOf(router.state.location.search as Record<string, unknown>)).toEqual({ task: '36470', list: 'legal-responses', words: {} });
      expect(was(router).search).toMatchObject({ owner: 'bot:lo' });
      expect(openedFromList(router as unknown as Steps)).toBe(true);
    });

    it('Request changes sent from the Comments box opens the row below it in the pipeline list @approvals', async () => {
      const ship = req({ requirement_id: 'rship', line: 'Ship it?', shows: [] });
      const asking = { ...matter, documents: [], to_leave: [ship] } as TaskData;
      const done = { ...asking, to_leave: [{ ...ship, may: ['undo'], answer: { id: 'a8', value: 'no', by: 'human:me', at: '2026-11-19T10:14:00Z', note: 'Add tests' } }] } as TaskData;
      serve((url) => (url.endsWith('/asks/rship/answer') ? { body: { task: done } } : null));
      const own = reply;
      reply = (url, method) =>
        method === 'GET' && (url.includes('/api/v2/tasks/%2336461') || url.endsWith('/api/v2/tasks/19ca7418'))
          ? { body: { task: asking, runs: [], children: [], can_comment: true, mover: true } }
          : url.endsWith('/oks/rship')
            ? { status: 404, body: {} }
            : own(url, method);
      const aims: { a: Aim; send?: (text: string) => Promise<boolean> }[] = [];
      const router = show(
        <AimContext value={(a, send) => aims.push({ a, send })}>
          <Modal n="36461" />
        </AimContext>,
        '/tasks/legal-responses?owner=bot%3Alo',
      );
      await act(() => pressCard(router, '/tasks/legal-responses/36461', 'legal-responses'));
      noteList({ pipeline: 'legal-responses', open: '36461', rows: [row('19ca7418', 36461), row('a2', 36470)] });
      const box = await decision();
      fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
      expect(aims).toHaveLength(1);
      await act(async () => void (await aims[0]!.send!('Add tests')));
      await waitFor(() => expect(was(router).pathname).toBe('/tasks/legal-responses/36470'));
      expect(openOf(router.state.location.search as Record<string, unknown>)).toEqual({ task: '36470', list: 'legal-responses', words: {} });
      expect(was(router).search).toMatchObject({ owner: 'bot:lo' });
      expect(openedFromList(router as unknown as Steps)).toBe(true);
    });

    it('stays on the task while another ask on it waits, then opens the next row after its last answer @approvals', async () => {
      const ship = req({ requirement_id: 'rship', line: 'Ship it?', shows: [] });
      const asking = { ...matter, documents: [], to_leave: [...(matter.to_leave ?? []), ship] } as TaskData;
      const done = { ...asking, to_leave: [...(matter.to_leave ?? []), { ...ship, met: true, may: ['undo'], answer: { id: 'a9', value: 'ok', by: 'human:me', at: '2026-11-19T10:05:00Z', note: null } }] } as TaskData;
      serve((url) => (url.endsWith(`/asks/${rid}/ok`) ? { body: { task: answered() } } : url.endsWith('/asks/rship/answer') ? { body: { task: done } } : null));
      const own = reply;
      reply = (url, method) =>
        method === 'GET' && (url.includes('/api/v2/tasks/%2336461') || url.endsWith('/api/v2/tasks/19ca7418'))
          ? { body: { task: asking, runs: [], children, can_comment: true, mover: true } }
          : url.endsWith('/oks/rship')
            ? { status: 404, body: {} }
            : own(url, method);
      const router = show(<Modal n="36461" />, '/tasks/legal-responses');
      await act(() => pressCard(router, '/tasks/legal-responses/36461/email', 'legal-responses'));
      noteList({ pipeline: 'legal-responses', open: '36461', rows: [row('19ca7418', 36461), row('a2', 36470)] });
      const box = (named: string) =>
        waitFor(() => {
          const found = screen.getAllByRole('region', { name: 'The decision' }).find((b) => within(b).queryByText(named));
          expect(found).toBeTruthy();
          return found as HTMLElement;
        });
      fireEvent.click(await ready(await box('Email to Dana Ruiz')));
      await waitFor(() => expect(sent.map((x) => x.url)).toEqual([`/api/v2/tasks/b78be168/asks/${rid}/ok`]));
      await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Sending to dana@example.test'));
      // Ship it? still waits on the person: the task stays open
      const last = await box('Ship it?');
      await act(async () => {});
      expect(was(router).pathname).toMatch(/^\/tasks\/legal-responses\/36461(\/|$)/);
      fireEvent.click(await ready(last));
      await waitFor(() => expect(sent.some((x) => x.url.endsWith('/asks/rship/answer'))).toBe(true));
      await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Approved'));
      await waitFor(() => expect(was(router).pathname).toBe('/tasks/legal-responses/36470'));
      expect(openOf(router.state.location.search as Record<string, unknown>)).toEqual({ task: '36470', list: 'legal-responses', words: {} });
    });

    it('closes back to the board at the end of the pipeline list after Approve and after Request changes @approvals', async () => {
      const router = await approveBeside([row('a1', 36450), row('19ca7418', 36461)]);
      await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/legal-responses'));
      await waitFor(() => expect(router.state.location.search).toEqual({ owner: 'bot:lo' }));

      cleanup();
      forgetPlaces();
      queryClient.clear();
      queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
      serve((url) => (url.endsWith(`/asks/${rid}/answer`) ? { body: { task: changesAsked('Shorter') } } : null));
      const second = show(<Modal n="36461" />, '/tasks/legal-responses?owner=bot%3Alo');
      await act(() => pressCard(second, '/tasks/legal-responses/36461/email', 'legal-responses'));
      noteList({ pipeline: 'legal-responses', open: '36461', rows: [row('a1', 36450), row('19ca7418', 36461)] });
      const box = await decision();
      fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
      fireEvent.change(within(box).getByRole('textbox', { name: 'What should change?' }), { target: { value: 'Shorter' } });
      fireEvent.click(within(box).getByRole('button', { name: 'Send' }));
      await waitFor(() => expect(second.state.location.pathname).toBe('/tasks/legal-responses'));
      await waitFor(() => expect(second.state.location.search).toEqual({ owner: 'bot:lo' }));
    });

    it('opened by a related task’s link or a standalone link over the board, Approve stays on the task @approvals', async () => {
      serve((url) => (url.endsWith(`/asks/${rid}/ok`) ? { body: { task: answered() } } : null));
      // related task's link from a task opened from the board
      const related = show(<Modal n="36461" />, '/tasks/legal-responses?owner=bot%3Alo');
      await act(() => pressCard(related, '/tasks/legal-responses/36450', 'legal-responses'));
      await act(() => related.navigate({ href: '/tasks/legal-responses/36461/email' }));
      noteList({ pipeline: 'legal-responses', open: '36461', rows: [row('19ca7418', 36461), row('a2', 36470)] });
      fireEvent.click(await ready(await decision()));
      await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Sending to dana@example.test'));
      await act(async () => {});
      expect(was(related).pathname).toMatch(/^\/tasks\/legal-responses\/36461(\/|$)/);

      // standalone link (not clicked inside any list)
      cleanup();
      forgetPlaces();
      queryClient.clear();
      queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
      const standalone = show(<Modal n="36461" />, '/tasks/legal-responses?owner=bot%3Alo');
      await act(() => standalone.navigate({ href: '/tasks/legal-responses/36461/email' }));
      noteList({ pipeline: 'legal-responses', open: '36461', rows: [row('19ca7418', 36461), row('a2', 36470)] });
      fireEvent.click(await ready(await decision()));
      await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Sending to dana@example.test'));
      await act(async () => {});
      expect(was(standalone).pathname).toMatch(/^\/tasks\/legal-responses\/36461(\/|$)/);
    });
  });

  it('a refused Approve says why, over the email, with Approve there to press again @approvals', async () => {
    let refuse = () => {};
    serve(() => new Promise<Reply>((done) => (refuse = () => done({ status: 422, body: { error: { code: 'ok_refused', detail: 'This OK is no longer asked.' } } }))));
    open();
    fireEvent.click(await ready(await decision()));
    await waitFor(() => expect(sent.map((x) => x.url)).toEqual([`/api/v2/tasks/b78be168/asks/${rid}/ok`]));
    // while it is sent, the email and its decision stay on screen
    await act(async () => {});
    expect(screen.getByText('Dear Ms. Ruiz, our response is attached.')).toBeTruthy();
    await act(async () => refuse());
    const box = await decision();
    expect((await within(box).findByRole('alert')).textContent).toContain('This OK is no longer asked.');
    expect(within(box).getByRole('button', { name: 'Approve' })).toBeTruthy();
    expect(screen.getByText('Dear Ms. Ruiz, our response is attached.')).toBeTruthy();
  });

  it('Request changes answers the sub-task’s ask @approvals', async () => {
    serve((url) => (url.endsWith(`/asks/${rid}/answer`) ? { body: { task: send(req({ requirement_id: rid, may: ['undo'], answer: { id: 'a8', value: 'no', by: 'human:me', at: '2026-11-19T10:14:00Z', note: 'Shorter' } } as Partial<TaskRequirement>)) } } : null));
    queryClient.setQueryData(pipelinesQuery.queryKey, [{ id: 'legal-responses', name: 'Legal responses', stages: [] }] as never);
    const router = open();
    const box = await decision();
    fireEvent.click(within(box).getByRole('button', { name: 'Request changes' }));
    fireEvent.change(within(box).getByRole('textbox', { name: 'What should change?' }), { target: { value: 'Shorter' } });
    fireEvent.click(within(box).getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(sent).toEqual([{ url: `/api/v2/tasks/b78be168/asks/${rid}/answer`, body: { value: 'no', note: 'Shorter' } }]));
    expect(await screen.findByText(/^Changes asked/)).toBeTruthy();
    // nothing else on it waits on the person, but it was opened from a link, not a list: it stays open
    await act(async () => {});
    expect(was(router).pathname).toMatch(/^\/tasks\/legal-responses\/36461(\/|$)/);
  });
});

describe('an email’s OK reads with the matter it answers', () => {
  it('shows the matter’s open key dates in one line above the email @approvals', async () => {
    shown = task({ title: 'Send: Re: Notice of claim → dana@example.test' });
    // In the API's order: a timed deadline (03:00 UTC Dec 8, the evening of Dec 7 in the company's zone) before an all-day
    // Dec 8. A string sort would put the all-day date first, so the test fails if the strip sorts.
    const dates = [
      { id: 'd1', label: 'Hearing', starts_at: null, due_at: '2026-12-08T03:00:00Z', done_at: null },
      { id: 'd2', label: 'Reply due', starts_at: null, due_at: '2026-12-08', done_at: null },
      { id: 'd3', label: 'Old date', starts_at: null, due_at: '2026-10-01', done_at: '2026-10-02' },
    ];
    const matter = task({ id: 't5', number: 40, title: 'Late-delivery claim: Dana Ruiz', pipeline_id: 'p9', to_leave: [], matter: { dates } as unknown as TaskData['matter'] });
    reply = (url) => {
      if (url.includes('/api/v2/tasks/%2312') || url.endsWith('/api/v2/tasks/t1'))
        return { body: { task: shown, runs: [], children: [], parent: { id: 't5', title: matter.title, label: null, step: null } } };
      if (url.endsWith('/api/v2/tasks/t5')) return { body: { task: matter, runs: [], children: [] } };
      return null;
    };
    show(<TaskPage task="12" tab="email" />, '/tasks/p1/12/email');
    // Date then label, one line; the expected dates come from the same formatter, so no clock is pinned.
    const line = `${matterWhen('2026-12-08T03:00:00Z')} Hearing · ${matterWhen('2026-12-08')} Reply due`;
    expect(await screen.findByText(line)).toBeTruthy();
    expect(screen.queryByText(/Old date/)).toBeNull();
  });
});

describe('an open task reads itself afresh', () => {
  const asked = { state: 'person', who: 'human:me', line: 'Send the label?', requirement_id: 'r9', since: null, until: null, ask: true };
  const open = () =>
    show(
      <>
        <TaskPage task="12" />
        <TaskChat task="12" />
      </>,
      '/tasks/p1/12',
    );
  beforeAll(() => installPatchers());

  it('an ask answered while the route reads the task: the page opens on a fresh read, and nothing is canceled @live', async () => {
    const stale = task({ to_leave: [], waits: [asked] } as Partial<TaskData>);
    let land!: () => void;
    const gate = new Promise<void>((done) => (land = done));
    // the route's first read (by the task's number) left before the ask was answered, and answers after: with it still open
    reply = (url, method) => (method === 'GET' && url.includes('/api/v2/tasks/%2312') ? gate.then(() => ({ body: { task: stale, runs: [], children: [], can_comment: true, mover: true } })) : null);
    const loading = loadTask(queryClient, '12');
    act(() => dispatch('tasks', [{ seq: 5, id: 't1', kind: 'ask', kinds: ['ask'] }]));
    shown = task({ to_leave: [], waits: [], version: 4 } as Partial<TaskData>);
    land();
    await loading;
    open();
    await screen.findByRole('region', { name: 'Chat with Legal Owner' });
    await waitFor(() => expect(queryClient.getQueryData<TaskData>(keys.tasks.detail('t1'))?.version).toBe(4));
    expect(queryClient.getQueryData<TaskData>(keys.tasks.detail('t1'))?.waits).toEqual([]);
  });
});

/* A card that is a row of Comments' list can go while its answer is on its way (scrolled away, or its ask settled
   first): the page still hears the answer. Anywhere else a card that went says nothing to the page. */
describe('an answer that lands after its card went', () => {
  const heard: unknown[] = [];
  let off = () => {};
  afterEach(() => {
    off();
    heard.length = 0;
  });

  const answerThenGo = (owned: boolean) => {
    off = onAnswered((a) => heard.push(a));
    const { result, unmount } = renderHook(() => useAnswering(), { wrapper: ({ children }) => <PageAnswers value={owned}>{children}</PageAnswers> });
    unmount();
    result.current.moveOn();
  };

  it('reaches the page when its row went from a list the page owns', () => {
    answerThenGo(true);
    expect(heard).toHaveLength(1);
  });

  it('says nothing when a card elsewhere went', () => {
    answerThenGo(false);
    expect(heard).toHaveLength(0);
  });
});
