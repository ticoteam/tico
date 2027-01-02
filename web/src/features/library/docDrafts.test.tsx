import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
// eslint-disable-next-line no-restricted-imports -- the test lends its router to dispatch, as the shell's ActionsRoot does
import { bind } from '@/actions/bind';
import { queryClient } from '@/data';
import { clearHeld } from '@/data/held';
import { Toasts } from '@/kit/Toast';
import './actions';
import { DocPage } from './DocPage';
import { docQuery, docVersionsQuery } from './queries';

/* What is typed in a doc is never lost without a word, and its text can be selected and pressed into. A reload is the
   page's `pagehide`, then a fresh page. Made-up docs only. */

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const BODY = '# Plan\n\nGrow slowly.\n\n- One [guide](https://acme.example/open)\n- Two offices\n\n## Next\n\nHire two people.\n\nSome **bold** words end it.';
const doc = (over: Record<string, unknown> = {}) =>
  ({ id: 'd1', title: 'Plan', path: 'plan.md', body: BODY, version: 3, locked: false, archived: false, updated_at: '2026-11-01T00:00:00Z', updated_by_id: '', updated_by_name: 'Sam', ...over }) as never;

let patches: { version: number; body?: string }[];
let answer: (url: string, body: { version: number; body?: string }) => Response | Promise<Response>;

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  patches = [];
  answer = (_url, sent) => Response.json({ doc: doc({ body: sent.body, version: sent.version + 1 }) });
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method === 'PATCH' || init?.method === 'POST') {
      const sent = JSON.parse(String(init.body));
      patches.push(sent);
      return answer(String(url), sent);
    }
    return Response.json({ docs: [], next_cursor: null, versions: [] });
  });
});
afterEach(() => {
  cleanup();
  clearHeld(); // a save never answered holds back no other test's
  getSelection()?.removeAllRanges();
  vi.unstubAllGlobals();
});

const ME = { id: 'human:me', email: '', role: 'person', slug: null };
function open(id = 'd1', shown = doc(), me: typeof ME | null = ME) {
  queryClient.clear();
  if (me) queryClient.setQueryData(['me'], me);
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(docQuery('d1').queryKey, shown);
  queryClient.setQueryData(docVersionsQuery('d1').queryKey, []);
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({ getParentRoute: () => root, path: `/library/${id}`, component: () => <DocPage doc={id} search={{}} /> });
  const any = createRoute({ getParentRoute: () => root, path: '$', component: () => null });
  const router = createRouter({ routeTree: root.addChildren([page, any]), history: createMemoryHistory({ initialEntries: [`/library/${id}`] }) });
  bind({ router });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}
function reload(id?: string, shown?: never, me?: null) {
  window.dispatchEvent(new Event('pagehide'));
  cleanup();
  return open(id, shown, me);
}
const editor = () => screen.findByRole<HTMLTextAreaElement>('textbox', { name: 'Text' });
const type = (el: HTMLElement, value: string) => fireEvent.change(el, { target: { value } });
/** Press a drawn text as a mouse does: down (which focuses the text), the caret or selection it leaves, up. */
async function press(words: string, from: number, to = from) {
  const el = await screen.findByText(words);
  const read = screen.getByLabelText('Text');
  fireEvent.pointerDown(el);
  act(() => read.focus());
  getSelection()!.setBaseAndExtent(el.firstChild!, from, el.firstChild!, to);
  fireEvent.click(el);
}

describe('unsaved doc text', () => {
  it('a new doc left without a title has its text on return, until it is made', async () => {
    const router = open('new');
    type(await editor(), 'Two roles.');
    await act(() => router.navigate({ to: '/library' }));
    cleanup();
    open('new');
    expect((await editor()).value).toBe('Two roles.');
    reload('new');
    expect((await editor()).value).toBe('Two roles.');

    answer = () => Response.json({ doc: doc({ id: 'd9', version: 1 }) });
    fireEvent.click(screen.getByRole('heading', { name: 'Title' }));
    const title = await screen.findByRole('textbox', { name: 'Title' });
    type(title, 'Hiring');
    fireEvent.keyDown(title, { key: 'Enter' });
    await waitFor(() => expect(patches).toMatchObject([{ title: 'Hiring', body: 'Two roles.' }]));
    await waitFor(() => expect(localStorage.length).toBe(0));
    reload('new');
    expect((await editor()).value).toBe('');
  });

  it('a new doc the server refuses keeps its text', async () => {
    answer = () => Response.json({ error: { code: 'bad' } }, { status: 422 });
    open('new');
    type(await editor(), 'Two roles.');
    fireEvent.click(screen.getByRole('heading', { name: 'Title' }));
    const title = await screen.findByRole('textbox', { name: 'Title' });
    type(title, 'Hiring');
    fireEvent.keyDown(title, { key: 'Enter' });
    await waitFor(() => expect(patches).toHaveLength(1));
    reload('new');
    expect((await editor()).value).toBe('Two roles.');
  });

  it('an edit is back after a reload with the cursor still in it, and Save sends it', async () => {
    open();
    fireEvent.focus(await screen.findByLabelText('Text'));
    type(await editor(), 'Grow fast.');
    reload();
    expect((await editor()).value).toBe('Grow fast.');
    expect(patches).toEqual([]);
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(patches).toEqual([{ version: 3, body: 'Grow fast.' }]));
    await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Text' })).toBeNull());
    await waitFor(() => expect(localStorage.length).toBe(0));
  });

  it.each(['d1', 'new'])('text is back on a page (%s) drawn before it knows the person', async (id) => {
    open(id);
    if (id === 'd1') fireEvent.focus(await screen.findByLabelText('Text'));
    type(await editor(), 'Grow fast.');
    let know!: () => void;
    const known = new Promise<void>((r) => (know = r));
    vi.stubGlobal('fetch', async (url: string) => {
      if (url !== '/api/v2/me') return Response.json({ docs: [], next_cursor: null, versions: [] });
      await known;
      return Response.json({ actor: ME.id, email: '', role: 'member' });
    });
    reload(id, undefined, null);
    await act(async () => know());
    expect((await editor()).value).toBe('Grow fast.');
  });

  it('an edit brought back can be dropped, and stays dropped', async () => {
    open();
    fireEvent.focus(await screen.findByLabelText('Text'));
    type(await editor(), 'Grow fast.');
    reload();
    fireEvent.click(await screen.findByRole('button', { name: 'Drop it' }));
    expect(await screen.findByText('Grow slowly.')).toBeTruthy();
    reload();
    expect(await screen.findByText('Grow slowly.')).toBeTruthy();
    expect(patches).toEqual([]);
  });

  it('a save that landed as the tab closed leaves nothing to bring back', async () => {
    answer = () => new Promise(() => {});
    open();
    fireEvent.focus(await screen.findByLabelText('Text'));
    const text = await editor();
    type(text, 'Grow fast.');
    fireEvent.blur(text);
    await waitFor(() => expect(patches).toHaveLength(1));
    reload('d1', doc({ body: 'Grow fast.', version: 4 }));
    expect(await screen.findByText('Grow fast.')).toBeTruthy();
    expect(screen.queryByRole('status')).toBeNull();
    expect(localStorage.length).toBe(0);
  });

  it('text typed on a version changed since waits to be used, and typing in the newer text does not cover it', async () => {
    open();
    fireEvent.focus(await screen.findByLabelText('Text'));
    type(await editor(), 'Mine.');
    const newer = doc({ body: 'Theirs.', version: 4 });
    reload('d1', newer);
    fireEvent.focus(await screen.findByLabelText('Text'));
    type(await editor(), 'Theirs, and more.');
    reload('d1', newer);
    expect((await editor()).value).toBe('Theirs, and more.');
    fireEvent.click(screen.getByRole('button', { name: 'Drop it' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Use mine' }));
    expect((await editor()).value).toBe('Mine.');
    reload('d1', newer);
    expect((await editor()).value).toBe('Mine.');
  });

  it('words typed while a save is on its way are kept as typed on the version it made', async () => {
    let send!: (r: Response) => void;
    answer = () => new Promise((r) => (send = r));
    open();
    fireEvent.focus(await screen.findByLabelText('Text'));
    const text = await editor();
    type(text, 'First.');
    fireEvent.blur(text);
    await waitFor(() => expect(patches).toHaveLength(1));
    fireEvent.focus(text);
    type(text, 'First. Second.');
    const saved = doc({ body: 'First.', version: 4 });
    await act(async () => send(Response.json({ doc: saved })));
    await waitFor(() => expect(queryClient.getQueryData<{ version: number }>(docQuery('d1').queryKey)?.version).toBe(4));
    reload('d1', saved);
    expect((await editor()).value).toBe('First. Second.');
  });
});

describe('pressing a doc’s text', () => {
  it('a drag selects the words and opens no editor', async () => {
    open();
    await press('Grow slowly.', 0, 11);
    expect(screen.queryByRole('textbox', { name: 'Text' })).toBeNull();
    expect(getSelection()?.toString()).toBe('Grow slowly');
    // the window loses the focus and has it again: still no editor
    const read = screen.getByLabelText('Text');
    fireEvent.blur(read);
    fireEvent.focus(read);
    expect(screen.queryByRole('textbox', { name: 'Text' })).toBeNull();
  });

  it.each([
    ['Hire two people.', 5, 'two people.'],
    ['Two offices', 4, 'offices'],
    ['Next', 0, 'Next'],
  ])('a press in “%s” puts the cursor there', async (words, at, after) => {
    open();
    await press(words, at);
    const text = await editor();
    expect(document.activeElement).toBe(text);
    const cursor = text.value.slice(0, text.selectionStart).trimEnd().length;
    expect(text.value.slice(cursor).replace(/^[\s#-]+/, '').startsWith(after)).toBe(true);
    expect(text.selectionEnd).toBe(text.selectionStart);
  });

  it('a press after bold words is past their marks', async () => {
    open();
    const el = await screen.findByText('bold');
    getSelection()!.setBaseAndExtent(el.nextSibling!, 1, el.nextSibling!, 1);
    fireEvent.click(el.parentElement!);
    const text = await editor();
    expect(text.value.slice(text.selectionStart)).toBe('words end it.');
  });

  it.each([
    ['front matter', '---\nowner: Sam\n---\n\nFirst part.\n\nLast part.'],
    ['Windows line ends', 'First part.\r\n\r\n[a]: https://acme.example\r\n\r\nLast part.'],
  ])('counts past %s', async (_what, body) => {
    open('d1', doc({ body }));
    await press('Last part.', 5);
    const text = await editor();
    expect(text.value.slice(text.selectionStart).trim()).toBe('part.');
  });
});
