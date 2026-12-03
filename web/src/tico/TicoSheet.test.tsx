import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { onJump, ticoRoomQuery, waitsQuery } from '@/conversation';
import { queryClient } from '@/data';
import { startLive, stopLive } from '@/live';
import { FakeEventSource, opening } from '@/live/fake-stream';
import { SheetContext, type SheetControls } from '@/shell/Sheet';
import { dot } from '@/tico/dot';
import { PhoneCards } from '@/shell/phone';
import { closeSearch, searchState } from '@/search/state';
import { dotsFor, MAX_DOTS } from './AskStrip';
import { resetIntros } from './Intro';
import { INTROS, play } from './intros';
import { ticoPowerQuery } from './queries';
import { TicoSheet } from './TicoSheet';

/** The last show()'s query client. */
let shown: QueryClient;

async function show(tree: () => ReactNode, read = false, room: string | null = null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  shown = client;
  // `read`: the power and the room come from the server (GET /api/v2/assistant/info), not the cache
  if (!read) {
    client.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant', can_turn_on: false, state: 'active' });
    client.setQueryData(ticoRoomQuery.queryKey, room);
    client.setQueryData(['me'], { id: 'human:ana', email: '', role: 'person', slug: null });
    const actors = [
      { id: 'human:ana', kind: 'person', name: 'Ana' },
      { id: 'human:sam', kind: 'person', name: 'Sam Lee' },
      { id: 'bot:qa', kind: 'agent', name: 'QA', slug: 'qa' },
    ];
    client.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
  }
  const router = createRouter({ routeTree: createRootRoute({ component: tree }), history: createMemoryHistory({ initialEntries: ['/'] }) });
  const { container } = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  await waitFor(() => expect(container.querySelector('.tico-head')).toBeTruthy());
  return container;
}

describe("Tico's Dot", () => {
  it('sits once in the head on a desktop', async () => {
    const page = await show(() => <TicoSheet />);
    expect(page.querySelectorAll('.tico-head .dw')).toHaveLength(1);
  });

  it('sits once on a phone: on the bar’s Tico icon, the card’s head has none of its own', async () => {
    const page = await show(() => <PhoneCards page={<p>Tasks</p>} tico={<TicoSheet />} menu={null} />);
    expect(page.querySelectorAll('.dw')).toHaveLength(1);
    expect(page.querySelectorAll('.tabbar .tab-tico .dw')).toHaveLength(1);
  });
});

describe("Tico's head", () => {
  afterEach(() => closeSearch());

  /* What the server answers: an open task Ana asked for with nothing asked of her (`follow`: QA is on it), `asks` For
     you items on tasks, then a Confirm card with no task (`card`), an empty feed and an empty chat. */
  function serve(asks: number, card = true, more: object[] = [], seen: string[] = [], follow = true) {
    const items = [
      ...Array.from({ length: asks }, (_, i) => ({
        id: `v1:r${i}`,
        kind: 'ask',
        task_id: `t${i}`,
        requirement_id: `r${i}`,
        line: `Approve release ${i}?`,
        since: new Date().toISOString(),
        task: { id: `t${i}`, number: 100 + i, title: `Release ${i}`, pipeline_id: 'eng', stage_id: 'qa', owner_id: 'bot:qa', late: false, stuck: false },
      })),
      ...(card ? [{ id: 'tico_ok:c1', kind: 'tico_ok', line: 'Make a change in Tico', since: new Date().toISOString(), conversation_id: 'room1', message_id: 'm-ok' }] : []),
      ...more,
    ];
    vi.stubGlobal('fetch', async (url: string) => {
      const u = new URL(String(url), 'http://x');
      seen.push(u.pathname);
      const body =
        u.pathname === '/api/v2/tasks'
          ? { tasks: follow && u.searchParams.get('status') === 'open' ? [{ id: 'k1', number: 1, title: 'Fix the login bug', status: 'open', owner_id: 'bot:qa', requester_id: 'human:ana', updated_at: new Date().toISOString() }] : [], next_after: null }
          : u.pathname === '/api/v2/needs-you'
            ? { items, next: null }
            : u.pathname === '/api/v2/assistant/feed'
              ? { tz: 'UTC', days: [], blockers: [] }
              : u.pathname.endsWith('/timeline')
                ? { messages: [], next_cursor: null }
                : {};
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
  }

  it('has an amber dot for each thing that waits on the person, then a green ring for a task someone else is on, one button opening them', async () => {
    serve(2);
    const page = await show(() => <TicoSheet />, false, 'room1');
    const strip = await waitFor(() => {
      const b = page.querySelector<HTMLButtonElement>('.tico-head > .head-status button.as');
      expect(b).toBeTruthy();
      return b!;
    });
    // the two asks and the Confirm card amber; the open task Ana asked for that QA is on, a green ring after them
    expect(strip.querySelectorAll('.as-dot')).toHaveLength(3);
    expect([...strip.querySelectorAll('i')].map((d) => d.className)).toEqual(['as-dot', 'as-dot', 'as-dot', 'as-on']);
    expect(page.querySelector('.sd-dot')).toBeNull();
    expect(page.querySelector('.tracker')).toBeNull();
    fireEvent.click(strip);
    const rows = [...page.querySelectorAll('.as-drop .as-row')];
    // each ask's row says what is needed, not the task's title, and opens its task; the followed task's, its title
    expect(rows.map((r) => r.querySelector('.as-line')?.textContent)).toEqual(['Approve release 0?', 'Approve release 1?', 'Make a change in Tico', 'Fix the login bug']);
    expect(rows.map((r) => r.getAttribute('href'))).toEqual(['/task/100', '/task/101', null, '/task/1']);
    fireEvent.pointerDown(document.body);
    expect(page.querySelector('.as-drop')).toBeNull();
  });

  it('folded, reads neither its feed nor the asks for its strip; open, it reads both', async () => {
    const read: string[] = [];
    serve(1, true, [], read);
    const at = (state: 'open' | 'fold') => ({ id: 'tico' as const, state, peek: false, folded: state === 'fold', canFold: true, toggleFold: () => {}, tucked: [] });
    const folded = await show(() => <SheetContext value={at('fold')}><TicoSheet /></SheetContext>, false, 'room1');
    await act(async () => {});
    expect(read.filter((p) => p.endsWith('/timeline'))).toEqual([]);
    expect(read).not.toContain('/api/v2/assistant/feed');
    expect(read).not.toContain('/api/v2/needs-you');
    expect(folded.querySelector('.head-status button.as')).toBeNull();
    cleanup();
    const open = await show(() => <SheetContext value={at('open')}><TicoSheet /></SheetContext>, false, 'room1');
    await waitFor(() => expect(open.querySelector('.tico-head > .head-status button.as')).toBeTruthy());
    expect(read).toContain('/api/v2/assistant/feed');
    expect(read).toContain('/api/v2/needs-you');
    expect(read.some((p) => p.endsWith('/timeline'))).toBe(true);
  });

  it('folded, still turns the Dot on while Tico runs; its chat is read at the first open and stays drawn folded again', async () => {
    const read: string[] = [];
    serve(0, false, [], read);
    const set = vi.spyOn(dot, 'set');
    onTestFinished(() => set.mockRestore());
    let fold: (state: SheetControls['state']) => void = () => {};
    function Framed() {
      const [state, setState] = useState<SheetControls['state']>('fold');
      fold = setState;
      return (
        <SheetContext value={{ id: 'tico', state, peek: false, folded: state === 'fold', canFold: true, toggleFold: () => {}, tucked: [] }}>
          <TicoSheet />
        </SheetContext>
      );
    }
    const page = await show(() => <Framed />, false, 'room1');
    // Tico's status row in its room: working on a step
    act(() => void shown.setQueryData(waitsQuery('room1').queryKey, { bots: [{ actor: 'bot:assistant', name: 'Tico', state: 'working', detail: 'Reading Finance', message_id: 'm1', run_id: 'r1', since: '2026-10-20T00:00:00Z' }] }));
    await waitFor(() => expect(set).toHaveBeenCalledWith('work'));
    expect(read.filter((p) => p.endsWith('/timeline'))).toEqual([]);
    act(() => fold('open'));
    await waitFor(() => expect(read.filter((p) => p.endsWith('/timeline'))).toHaveLength(1));
    await screen.findByLabelText('Message Tico');
    act(() => fold('fold'));
    // folded again, the chat stays (its place and its box) and reads nothing more
    expect(page.querySelector('[aria-label="Message Tico"]')).toBeTruthy();
    expect(read.filter((p) => p.endsWith('/timeline'))).toHaveLength(1);
  });

  it('shows at most eight dots and the rest as +N in the same button, and no strip with nothing waiting or followed', async () => {
    serve(11);
    const page = await show(() => <TicoSheet />, false, 'room1');
    await waitFor(() => expect(page.querySelectorAll('.as .as-dot')).toHaveLength(MAX_DOTS));
    // 12 amber and the followed task's ring: the amber fill the eight spots
    expect(page.querySelector('.as .as-more')?.textContent).toBe('+5');
    expect(page.querySelector('.as .as-on')).toBeNull();
    cleanup();
    vi.unstubAllGlobals();
    serve(0, false, [], [], false);
    const none = await show(() => <TicoSheet />, false, 'room1');
    await screen.findByLabelText('Message Tico');
    await waitFor(() => expect(none.querySelector('.tico-head .as-box')).toBeTruthy());
    expect(none.querySelector('.tico-head button.as')).toBeNull();
  });

  /** The strip's button once Needs you is read. */
  const stripOf = (page: HTMLElement) =>
    waitFor(() => {
      const b = page.querySelector<HTMLButtonElement>('.tico-head button.as');
      expect(b).toBeTruthy();
      return b!;
    });

  it('opens a taskless ask where it waits: a ❓ at its message in its chat, a Confirm card in place, a hold at its limit', async () => {
    const since = new Date().toISOString();
    serve(0, true, [
      { id: 'qmark:q9', kind: 'question', line: '❓ Which DSN for production?', since, from_id: 'bot:qa', conversation_id: 'dm1', message_id: 'm-q9' },
      { id: 'notice:usage_limit:ops', kind: 'notice', line: 'Ops: over its daily limit', since, from_id: 'bot:ops', notice: { cause: 'usage_limit', bot: 'ops', period: 'daily' } },
    ]);
    const jumps: string[] = [];
    onTestFinished(onJump('room1', (m) => jumps.push(`room1:${m}`)));
    onTestFinished(onJump('dm1', (m) => jumps.push(`dm1:${m}`)));
    const page = await show(() => <TicoSheet />, false, 'room1');
    fireEvent.click(await stripOf(page));
    const rows = () => [...page.querySelectorAll<HTMLElement>('.as-drop .as-row')];
    expect(rows().map((r) => [r.querySelector('.as-line')?.textContent, r.getAttribute('href')])).toEqual([
      ['Make a change in Tico', null],
      ['Which DSN for production?', '/threads/dm1'],
      ['Ops: over its daily limit', '/company/usage?view=limits&open=ops&limit=daily'],
      ['Fix the login bug', '/task/1'],
    ]);
    fireEvent.click(rows()[0]!);
    expect(jumps).toEqual(['room1:m-ok']);
    fireEvent.click(page.querySelector<HTMLButtonElement>('button.as')!);
    fireEvent.click(rows()[1]!);
    expect(jumps).toEqual(['room1:m-ok', 'dm1:m-q9']);
  });

  it('Escape closes its list and puts focus back on the strip; focus leaving closes it; a closed list takes no Escape', async () => {
    serve(2);
    const page = await show(() => <TicoSheet />, false, 'room1');
    const strip = await stripOf(page);
    fireEvent.click(strip);
    const row = page.querySelector<HTMLElement>('.as-drop .as-row')!;
    row.focus();
    expect(fireEvent.keyDown(row, { key: 'Escape' })).toBe(false); // taken: it goes no further
    expect(page.querySelector('.as-drop')).toBeNull();
    expect(document.activeElement).toBe(strip);
    // closed, an Escape is anyone else's
    expect(fireEvent.keyDown(strip, { key: 'Escape' })).toBe(true);
    fireEvent.click(strip);
    const box = screen.getByLabelText('Message Tico');
    fireEvent.blur(page.querySelector('.as-drop .as-row')!, { relatedTarget: box });
    expect(page.querySelector('.as-drop')).toBeNull();
    // Escape in the box is the box's: the strip is not open, and does not take focus
    box.focus();
    expect(fireEvent.keyDown(box, { key: 'Escape' })).toBe(true);
    expect(document.activeElement).toBe(box);
  });

  it('fits its dots to a narrow head, the rest in +N, at most eight however wide', () => {
    expect(dotsFor(11, null)).toBe(MAX_DOTS);
    expect(dotsFor(11, 1000)).toBe(MAX_DOTS);
    expect(dotsFor(3, 60)).toBe(3);
    // 100 px: four dots beside "+7"; never none
    expect(dotsFor(11, 100)).toBe(4);
    expect(dotsFor(11, 20)).toBe(1);
  });

  it('draws only the dots its measured slot holds', async () => {
    const was = Object.getOwnPropertyDescriptor(Element.prototype, 'clientWidth')!;
    Object.defineProperty(Element.prototype, 'clientWidth', {
      configurable: true,
      get(this: Element) {
        return this.classList.contains('as-box') ? 100 : 0;
      },
    });
    onTestFinished(() => {
      Object.defineProperty(Element.prototype, 'clientWidth', was);
    });
    serve(11);
    const page = await show(() => <TicoSheet />, false, 'room1');
    await waitFor(() => expect(page.querySelectorAll('.as .as-dot')).toHaveLength(4));
    // 12 amber and one followed task beyond the four shown
    expect(page.querySelector('.as .as-more')?.textContent).toBe('+9');
  });

  it('offers no @ list in its box: every message reaches Tico', async () => {
    serve(0);
    await show(() => <TicoSheet />, false, 'room1');
    const box = (await screen.findByLabelText('Message Tico')) as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: 'hi @' } });
    expect(screen.queryByRole('listbox')).toBeNull();
  });

  it('says a page’s first-visit intro as one of its own messages in the chat, nothing pinned over its box', async () => {
    serve(0, false);
    // jsdom lays nothing out: a box tall enough for the chat's virtual list to draw its rows
    const tall = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(600);
    const row = vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(35);
    onTestFinished(() => {
      tall.mockRestore();
      row.mockRestore();
      act(() => resetIntros());
    });
    const page = await show(() => <TicoSheet />, false, 'room1');
    await screen.findByLabelText('Message Tico');
    act(() => play('rules'));
    const line = await screen.findByText(INTROS.rules!.line);
    expect(line.closest('[data-target^="message:tmp:intro:rules"]')).toBeTruthy();
    expect(page.querySelector('.chat-foot')?.textContent).not.toContain(INTROS.rules!.line);
  });

  it('has search beside Tico: one click opens it, the cursor already in a field @s1190', async () => {
    const page = await show(() => <TicoSheet />);
    const head = page.querySelector<HTMLElement>('.tico-head')!;
    fireEvent.click(within(head).getByRole('button', { name: 'Search' }));
    expect(searchState().open).toBe(true);
    // the field that holds the cursor until the palette's own draws (search/state.ts)
    expect(document.activeElement?.tagName).toBe('INPUT');
  });
});

describe("Tico's sheet when its read fails", () => {
  afterEach(() => {
    stopLive();
    queryClient.clear();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  /** GET /api/v2/assistant/info fails as a restart does until `back` is set, then answers `info`. */
  function assistant(info: object) {
    const server: { back: boolean; asked: number; held: Promise<void> | null } = { back: false, asked: 0, held: null };
    vi.stubGlobal('fetch', async (url: string) => {
      if (String(url) !== '/api/v2/assistant/info') return json(404, { error: { code: 'not_found', detail: 'No.' } });
      server.asked++;
      await server.held;
      return server.back
        ? json(200, { bot: 'assistant', room_id: null, ...info })
        : json(503, { error: { code: 'starting', detail: 'Restarting.' } });
    });
    vi.stubGlobal('EventSource', FakeEventSource);
    return server;
  }

  it('says why in one line, logs it once, and reads again by itself once the stream is back', async () => {
    const server = assistant({ available: true, can_turn_on: false, state: 'active' });
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    // the stream is down with the server: connecting, not live
    startLive();
    await show(() => <TicoSheet />, true);
    expect(await screen.findByText("Tico didn't load · server restarting")).toBeTruthy();
    // it is read again by itself: no Try again
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    // the stream is back before the server is: the read goes out again with no click, fails again, and is the same
    // fault (not logged again)
    let answer = () => {};
    server.held = new Promise((done) => (answer = done));
    act(() => FakeEventSource.last.feed(opening(1)));
    await waitFor(() => expect(server.asked).toBe(2));
    // while it is on its way, Tico shows loading, not the fault
    await waitFor(() => expect(screen.queryByText(/didn't load/)).toBeNull());
    server.held = null;
    answer();
    expect(await screen.findByText("Tico didn't load · server restarting")).toBeTruthy();
    expect(warn).toHaveBeenCalledTimes(1);
    // the server is back: the stream drops and returns, and the read goes out again
    server.back = true;
    const opened = FakeEventSource.all.length;
    act(() => FakeEventSource.last.fail());
    await waitFor(() => expect(FakeEventSource.all).toHaveLength(opened + 1));
    act(() => FakeEventSource.last.feed(opening(5, 1)));
    expect(await screen.findByRole('img', { name: 'Tico has no chat yet' })).toBeTruthy();
    expect(screen.queryByText(/didn't load/)).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
  });

  it('a stopped company is not read again by itself: Try again reads it', async () => {
    let asked = 0;
    vi.stubGlobal('fetch', async (url: string) => {
      if (String(url) !== '/api/v2/assistant/info') return json(404, { error: { code: 'not_found', detail: 'No.' } });
      asked++;
      return json(503, { error: { code: 'stopped', detail: 'Stopped.' } });
    });
    vi.stubGlobal('EventSource', FakeEventSource);
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    await show(() => <TicoSheet />, true);
    expect(await screen.findByText("Tico didn't load · company stopped")).toBeTruthy();
    const before = asked;
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(asked).toBeGreaterThan(before));
  });

  it('reads the power again with the room, so a Tico that is off shows Turn on, not an empty chat', async () => {
    const server = assistant({ available: false, can_turn_on: true, state: 'archived' });
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    startLive();
    await show(() => <TicoSheet />, true);
    expect(await screen.findByText("Tico didn't load · server restarting")).toBeTruthy();
    server.back = true;
    act(() => FakeEventSource.last.feed(opening(1)));
    expect(await screen.findByRole('button', { name: 'Turn on' })).toBeTruthy();
    expect(screen.queryByRole('img', { name: 'Tico has no chat yet' })).toBeNull();
  });
});
