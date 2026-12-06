import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { jumpTo } from '@/conversation';
import { directoryQuery } from '@/data';
import { foldSheet } from '@/shell';
import { MAX_FACES, YourTurn } from './YourTurn';

/* Tico's bar on a desktop: who asks, as faces with the amber mark, from For you's read (Needs you's whole list), read
   only once something waits. */

const read = vi.hoisted(() => ({ count: 0, flow: vi.fn() }));
vi.mock('@/features/tasks/routing', async (orig) => ({
  ...(await orig<object>()),
  useFlowListLive: () => false,
  useForYouCount: () => read.count,
  flowQuery: { queryKey: ['flow'], queryFn: () => read.flow(), staleTime: Infinity },
}));
vi.mock('@/conversation', async (orig) => ({
  ...(await orig<object>()),
  jumpTo: vi.fn(),
  ticoRoomQuery: { queryKey: ['tico-room'], queryFn: async () => 'room', staleTime: Infinity },
}));
vi.mock('@/shell', async (orig) => ({ ...(await orig<object>()), foldSheet: vi.fn() }));
vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn(() => () => {}) }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const QA = { id: 'bot:qa', kind: 'agent', name: 'QA Owner', hue: 120 };
const ANA = { id: 'human:ana', kind: 'person', name: 'Ana Ruiz', hue: 30 };

const request = (id: string, about: string, from: string) => ({ id, kind: 'access', line: `Grant ${about}`, about, from_id: from, since: '' });
const flowOf = (n: number) => ({ count: n, items: [], requests: Array.from({ length: n }, (_, i) => request(`r${i}`, `Ask ${i}`, i % 2 ? 'human:ana' : 'bot:qa')) });

async function show() {
  const client = new QueryClient();
  client.setQueryData(directoryQuery.queryKey, { actors: [QA, ANA], byId: { [QA.id]: QA, [ANA.id]: ANA } } as never);
  const root = createRootRoute({ component: () => <YourTurn /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) });
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  await router.load();
}

beforeEach(() => {
  read.count = 0;
  read.flow.mockReset();
  vi.mocked(foldSheet).mockClear();
});

describe('YourTurn', () => {
  it('reads nothing and draws nothing while nothing waits on you', async () => {
    await show();
    expect(read.flow).not.toHaveBeenCalled();
    expect(screen.queryByRole('list', { name: 'Your turn' })).toBeNull();
  });

  it('draws who asks, each with the amber mark, named by what it is about, opening its own thing', async () => {
    read.count = 2;
    read.flow.mockResolvedValue(flowOf(2));
    await show();
    const list = await screen.findByRole('list', { name: 'Your turn' });
    const faces = within(list).getAllByRole('link');
    expect(faces.map((f) => f.getAttribute('aria-label'))).toEqual(['Ask 0', 'Ask 1']);
    expect(faces.map((f) => f.getAttribute('href'))).toEqual(['/tasks?ask=r0', '/tasks?ask=r1']);
    for (const f of faces) expect(within(f).getByRole('img', { name: 'Your turn' })).toBeTruthy();
    // the asker's face: an agent's is a rounded square, a person's round
    expect(faces[0]!.querySelector('.av.is-agent')).toBeTruthy();
    expect(faces[1]!.querySelector('.av.is-person')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /more$/ })).toBeNull();
  });

  it(`shows up to ${MAX_FACES} faces, then "+N", which opens Tico (its head lists them all)`, async () => {
    // three, as the mock draws them: a short window keeps the menu's foot under them (Frame.css lets them scroll too)
    expect(MAX_FACES).toBe(3);
    read.count = 8;
    read.flow.mockResolvedValue(flowOf(8));
    await show();
    const list = await screen.findByRole('list', { name: 'Your turn' });
    expect(within(list).getAllByRole('listitem')).toHaveLength(3);
    // Enter or Space clicks with no count: the press reaches the frame, which snaps a keyboard fold
    fireEvent.click(screen.getByRole('button', { name: '5 more' }), { detail: 0 });
    expect(foldSheet).toHaveBeenCalledWith('tico', false, expect.objectContaining({ detail: 0 }));
  });

  it('opens Tico on a Confirm card waiting in its own chat, at its message', async () => {
    read.count = 1;
    read.flow.mockResolvedValue({
      count: 1,
      items: [],
      taskless: [{ id: 'tico_ok:q1', kind: 'tico_ok', line: 'Which plan?', from_id: 'bot:qa', since: '', conversation_id: 'room', message_id: 'm1' }],
    });
    await show();
    fireEvent.click(await screen.findByRole('button', { name: 'Which plan?' }), { detail: 1 });
    expect(foldSheet).toHaveBeenCalledWith('tico', false, expect.objectContaining({ detail: 1 }));
    expect(jumpTo).toHaveBeenCalledWith('room', 'm1');
  });

  it("reaches a Confirm card waiting in another chat as the strip's row does: its chat's address, then its message", async () => {
    vi.mocked(jumpTo).mockClear();
    read.count = 1;
    read.flow.mockResolvedValue({
      count: 1,
      items: [],
      taskless: [{ id: 'tico_ok:q2', kind: 'tico_ok', line: 'Which vendor?', from_id: 'bot:qa', since: '', conversation_id: 'ops', message_id: 'm7' }],
    });
    await show();
    const face = await screen.findByRole('link', { name: 'Which vendor?' });
    expect(face.getAttribute('href')).toBe('/threads/ops');
    fireEvent.click(face);
    expect(jumpTo).toHaveBeenCalledWith('ops', 'm7');
    expect(foldSheet).not.toHaveBeenCalled(); // its own chat, not Tico's
  });
});
