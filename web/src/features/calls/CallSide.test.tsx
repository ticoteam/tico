import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, useParams } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Call } from '@/api/schema';
import { queryClient } from '@/data';
import type { CompanyRef, TicoDesktop } from '@/desktop';
import { CallSide, Transcript } from './CallSide';
import { callQuery, transcriptQuery } from './queries';
import type * as Session from './session';
import type { CallState } from './session';

// This window's own call, when a test sets it (left a moment ago); otherwise the real session's.
const mine = vi.hoisted(() => ({ now: null as Partial<CallState> | null }));
vi.mock('./session', async (orig) => {
  const real = await orig<typeof Session>();
  return { ...real, useCall: () => ({ ...real.useCall(), ...mine.now }) };
});

// The chat, faked: a few links of each kind, the in-app one moving through the router as real messages do.
vi.mock('@/conversation', async () => {
  const { Link } = await import('@tanstack/react-router');
  return {
    ticoRoomQuery: { queryKey: ['assistant', 'room'], queryFn: async () => 'th-tico' },
    readTicoInfo: async () => ({ bot: 'b1', room_id: 'th-tico' }),
    Conversation: ({ variant, title }: { variant: string; title?: string }) => (
      <div data-variant={variant} data-to={title}>
        <Link to="/tasks">A task</Link>
        <a href="https://example.com/a" target="_blank" rel="noreferrer">
          Outside
        </a>
        <a href="mailto:a@example.com">Mail</a>
      </div>
    ),
  };
});

const ROOM = 'r1';
const me: CompanyRef = { id: 'c1', origin: location.origin, name: 'Acme', email: '', active: true, self: true, signedOut: false, needs: 0 };

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false, staleTime: Infinity } });
});

let t: TicoDesktop;
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th1', participants: [], bots: [], state: 'live' } as unknown as Call);
  t = { companies: { list: vi.fn(async () => [me]), switchTo: vi.fn(async () => {}) } } as unknown as TicoDesktop;
  (window as { tico?: TicoDesktop }).tico = t;
});
afterEach(() => {
  mine.now = null;
  delete (window as { tico?: TicoDesktop }).tico;
  vi.restoreAllMocks();
});

function show(at: string, ticoBeside = false) {
  const root = createRootRoute({ component: () => <Outlet /> });
  const At = () => <CallSide room={useParams({ strict: false }).room ?? ROOM} ticoBeside={ticoBeside} />;
  const page = createRoute({ getParentRoute: () => root, path: '/call/$room', component: At });
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', component: () => <h1>Tasks</h1> });
  const router = createRouter({ routeTree: root.addChildren([page, tasks]), history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

it('a transcript that did not load says so, not that nothing was said', async () => {
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(Response.json({ error: { code: 'forbidden', detail: 'No.' } }, { status: 403 }));
  render(
    <QueryClientProvider client={queryClient}>
      <Transcript meeting="m1" room={ROOM} live={false} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("The transcript didn't load · no access")).toBeTruthy();
  expect(screen.queryByText('Nothing said yet')).toBeNull();
});

describe('links in the small call window’s chat', () => {
  it('open the app’s pages in the main window and outside pages in the browser; the window stays on its call', async () => {
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    const router = show(`/call/${ROOM}?window=1`);
    fireEvent.click(await screen.findByRole('link', { name: 'A task' }));
    await vi.waitFor(() => expect(t.companies.switchTo).toHaveBeenCalledWith('c1', `${location.origin}/tasks`));
    expect(router.state.location.pathname).toBe(`/call/${ROOM}`);
    fireEvent.click(screen.getByRole('link', { name: 'Outside' }));
    expect(open).toHaveBeenCalledWith('https://example.com/a', '_blank', 'noopener,noreferrer');
    const mail = new MouseEvent('click', { bubbles: true, cancelable: true });
    screen.getByRole('link', { name: 'Mail' }).dispatchEvent(mail);
    expect(mail.defaultPrevented).toBe(true);
    expect(open).toHaveBeenCalledTimes(1);
    expect(router.state.location.pathname).toBe(`/call/${ROOM}`);
  });

  it('move through the app as usual outside the small window', async () => {
    const router = show(`/call/${ROOM}`);
    fireEvent.click(await screen.findByRole('link', { name: 'A task' }));
    await screen.findByRole('heading', { name: 'Tasks' });
    expect(router.state.location.pathname).toBe('/tasks');
    expect(t.companies.switchTo).not.toHaveBeenCalled();
  });
});

describe('the call’s chat', () => {
  it('in Tico’s own room is Tico’s chat; with one agent it is to that agent, never “Teammate”', async () => {
    queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th-tico', participants: [], bots: ['b1'], state: 'live' } as unknown as Call);
    show(`/call/${ROOM}`);
    await vi.waitFor(() => expect(document.querySelector('[data-variant]')?.getAttribute('data-variant')).toBe('tico'));
    cleanup();
    const gm = { id: 'bot:gm', name: 'Growth Manager', kind: 'agent' };
    queryClient.setQueryData(['directory'], { actors: [gm], byId: { 'bot:gm': gm } });
    queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th1', participants: [], bots: ['gm'], state: 'live' } as unknown as Call);
    show(`/call/${ROOM}`);
    await vi.waitFor(() => expect(document.querySelector('[data-variant]')?.getAttribute('data-variant')).toBe('task'));
    expect(document.querySelector('[data-variant]')?.getAttribute('data-to')).toBe('Growth Manager');
    expect(document.body.textContent).not.toContain('Teammate');
  });
});

describe('one conversation, not two side by side', () => {
  it('in Tico’s own room with Tico’s sheet open beside it, the side leaves its Chat tab out and shows the transcript', async () => {
    queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th-tico', meeting_id: 'mt9', participants: [], bots: ['b1'], state: 'live' } as unknown as Call);
    queryClient.setQueryData(transcriptQuery('mt9').queryKey, { chunks: [{ seq: 1, speaker: 'Ana', start_ms: 3_000, text: 'Are they gone?' }], event_id: 2 });
    show(`/call/${ROOM}`, true);
    expect(await screen.findByText('Are they gone?')).toBeTruthy();
    expect(screen.queryByRole('tab', { name: 'Chat' })).toBeNull();
    expect(screen.getByRole('tab', { name: 'Transcript' }).getAttribute('aria-selected')).toBe('true');
    expect(document.querySelector('[data-variant]')).toBeNull();
  });

  it('on an ended call, whose page shows the transcript, opens on who was in it instead; its agents have left too', async () => {
    queryClient.setQueryData(callQuery(ROOM).queryKey, {
      id: ROOM,
      thread_id: 'th-tico',
      meeting_id: 'mt9',
      participants: [{ actor: 'human:ana', in_call: false }],
      bots: ['b1'],
      state: 'ended',
    } as unknown as Call);
    show(`/call/${ROOM}`, true);
    expect(await screen.findAllByText('Left')).toHaveLength(2);
    expect(screen.queryByText('In the call')).toBeNull();
    expect(screen.getByRole('tab', { name: /People/ }).getAttribute('aria-selected')).toBe('true');
    expect(screen.queryByRole('tab', { name: 'Chat' })).toBeNull();
  });

  it('starts another call opened beside it on that call’s own first tab, not the tab picked on the last', async () => {
    const other = 'r2';
    queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th1', meeting_id: 'mt9', participants: [], bots: [], state: 'live' } as unknown as Call);
    queryClient.setQueryData(callQuery(other).queryKey, { id: other, thread_id: 'th1', meeting_id: 'mt9', participants: [], bots: [], state: 'live' } as unknown as Call);
    queryClient.setQueryData(transcriptQuery('mt9').queryKey, { chunks: [], event_id: 0 });
    const router = show(`/call/${ROOM}`);
    fireEvent.click(await screen.findByRole('tab', { name: 'Transcript' }));
    expect(screen.getByRole('tab', { name: 'Transcript' }).getAttribute('aria-selected')).toBe('true');
    await act(() => router.navigate({ to: '/call/$room', params: { room: other } }));
    await vi.waitFor(() => expect(screen.getByRole('tab', { name: 'Chat' }).getAttribute('aria-selected')).toBe('true'));
  });

  it('counts a call just left here as ended, as its page does, though the call still reads live; its agents stay on', async () => {
    queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th-tico', meeting_id: 'mt9', participants: [], bots: ['b1'], state: 'live' } as unknown as Call);
    queryClient.setQueryData(transcriptQuery('mt9').queryKey, { chunks: [], event_id: 0 });
    mine.now = { callId: ROOM, phase: 'ended' };
    show(`/call/${ROOM}`, true);
    await vi.waitFor(() => expect(screen.getByRole('tab', { name: /People/ }).getAttribute('aria-selected')).toBe('true'));
    expect(screen.queryByRole('tab', { name: 'Chat' })).toBeNull();
    // you left; the call goes on with its agent in it
    expect(screen.getByText('In the call')).toBeTruthy();
  });

  it('keeps its Chat tab while Tico is folded, and in any other room whatever Tico shows', async () => {
    queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th-tico', participants: [], bots: ['b1'], state: 'live' } as unknown as Call);
    show(`/call/${ROOM}`);
    await vi.waitFor(() => expect(document.querySelector('[data-variant]')?.getAttribute('data-variant')).toBe('tico'));
    expect(screen.getByRole('tab', { name: 'Chat' })).toBeTruthy();
    cleanup();
    queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th1', participants: [], bots: [], state: 'live' } as unknown as Call);
    show(`/call/${ROOM}`, true);
    await vi.waitFor(() => expect(document.querySelector('[data-variant]')?.getAttribute('data-variant')).toBe('task'));
    expect(screen.getByRole('tab', { name: 'Chat' })).toBeTruthy();
  });
});

describe('Beside the call @s1046', () => {
  it('Chat is the call’s thread; Transcript what has been said; People who is in it and who left', async () => {
    queryClient.setQueryData(callQuery(ROOM).queryKey, {
      id: ROOM,
      thread_id: 'th1',
      meeting_id: 'mt9',
      participants: [
        { actor: 'human:ana', in_call: true },
        { actor: 'human:ben', in_call: false },
      ],
      bots: ['gm'],
      state: 'live',
    } as unknown as Call);
    queryClient.setQueryData(transcriptQuery('mt9').queryKey, { chunks: [{ seq: 1, speaker: 'Ana', start_ms: 5_000, text: 'Prices go up in May.' }], event_id: 4 });
    show(`/call/${ROOM}`);
    expect(await screen.findByRole('link', { name: 'A task' })).toBeTruthy();
    fireEvent.click(screen.getByRole('tab', { name: 'Transcript' }));
    expect(await screen.findByText('Prices go up in May.')).toBeTruthy();
    expect(screen.getByText('0:05')).toBeTruthy();
    fireEvent.click(screen.getByRole('tab', { name: /People/ }));
    expect(await screen.findAllByText('In the call')).toHaveLength(2);
    expect(screen.getByText('Left')).toBeTruthy();
  });
});

describe('a transcript line’s face', () => {
  it("is a kit 16 avatar in the line with the name, not a stretched 36 with title-size letters spilling over it", async () => {
    queryClient.setQueryData(callQuery(ROOM).queryKey, { id: ROOM, thread_id: 'th1', meeting_id: 'mt9', participants: [], bots: [], state: 'live' } as unknown as Call);
    queryClient.setQueryData(transcriptQuery('mt9').queryKey, { chunks: [{ seq: 1, speaker: 'human:chris', start_ms: 3_000, text: 'Are they gone?' }], event_id: 4 });
    show(`/call/${ROOM}`);
    fireEvent.click(await screen.findByRole('tab', { name: 'Transcript' }));
    await screen.findByText('Are they gone?');
    const av = document.querySelector('.ts .msg-meta > .face > .av');
    expect(av?.classList.contains('av-16')).toBe(true);
    expect(av?.classList.contains('av-x')).toBe(false);
  });
});
