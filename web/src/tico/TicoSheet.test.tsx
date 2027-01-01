import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { onJump, ticoRoomQuery, waitsQuery } from '@/conversation';
import { queryClient } from '@/data';
import { startLive, stopLive } from '@/live';
import { FakeEventSource, opening } from '@/live/fake-stream';
import { PhoneCards } from '@/shell/phone';
import { SheetContext, type SheetControls } from '@/shell/Sheet';
import { dot } from '@/tico/dot';
import { closeSearch } from '@/search/state';
import { HEAD_MARKS, marksFor } from '@/conversation/headMarks';
import { resetIntros } from './Intro';
import { INTROS, play } from './intros';
import { taskDetailQuery } from '@/features/task/exports';
import { flowQuery } from '@/features/tasks/routing';
import { ticoPowerQuery } from './queries';
import { archive } from './threads/act';
import { NEW } from './threads/model';
import { newThreadTitleNow, setNewThreadTitle, setOpenNow } from './threads/state';
import { TicoSheet } from './TicoSheet';
import { TicoOff } from './TicoOff';
import { NewThread } from './TicoChat';

it('starts an Assistant thread with a pasted transcript and no accompanying text', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  client.setQueryData(['me'], { id: 'human:ana' });
  const posts: { url: string; body: RequestInit['body'] }[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') posts.push({ url, body: init.body });
    const body = url === '/api/v2/assistant/threads' ? { id: 'thread-new', title: '' } : { message: { id: 'm1' } };
    return new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });
  });
  onTestFinished(() => {
    vi.unstubAllGlobals();
    queryClient.clear();
  });
  render(<QueryClientProvider client={client}><NewThread /></QueryClientProvider>);
  fireEvent.paste(screen.getByLabelText('Message Tico'), {
    clipboardData: { files: [], getData: () => 'x'.repeat(32 * 1024) },
  });
  fireEvent.click(screen.getByRole('button', { name: 'Send' }));
  await waitFor(() => expect(posts.map((post) => post.url)).toEqual([
    '/api/v2/assistant/threads',
    '/api/v2/uploads/assistant/messages',
  ]));
  const form = posts[1]!.body as FormData;
  expect(form.get('thread')).toBe('thread-new');
  expect(form.get('text')).toBe('');
  expect(form.get('files')).toMatchObject({ name: 'pasted-text.txt' });
});

/** The last show()'s query client. */
let shown: QueryClient;

/** `client`: the app's own cache, where a test needs what answers write there (they write to it, not to the sheet's). */
async function show(tree: () => ReactNode, read = false, room: string | null = null, bot = 'assistant', client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })) {
  shown = client;
  // `read`: the power and the room come from the server (GET /api/v2/assistant/info), not the cache
  if (!read) {
    client.setQueryData(ticoPowerQuery.queryKey, { available: true, bot, can_turn_on: false, state: 'active' });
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

  it('has an amber dot for each thing that waits on the person, then a hollow ring for a task someone else is on, one button opening them', async () => {
    serve(2);
    const page = await show(() => <TicoSheet />, false, 'room1');
    const strip = await waitFor(() => {
      const b = page.querySelector<HTMLButtonElement>('.tico-head > .head-status button.as');
      expect(b).toBeTruthy();
      return b!;
    });
    // the two asks and the Confirm card amber; the open task Ana asked for that QA is on, a hollow ring after them
    expect(strip.querySelectorAll('.as-dot')).toHaveLength(3);
    expect([...strip.querySelectorAll('i')].map((d) => d.className)).toEqual(['as-dot', 'as-dot', 'as-dot', 'as-on']);
    expect(page.querySelector('.sd-dot')).toBeNull();
    expect(page.querySelector('.tracker')).toBeNull();
    fireEvent.click(strip);
    const rows = [...page.querySelectorAll('.hl-drop .hl-row')];
    // each ask's row says what is needed, not the task's title, and opens its task; the followed task's, its title,
    // after a hairline
    expect(rows.map((r) => r.querySelector('.hl-line')?.textContent)).toEqual(['Approve release 0?', 'Approve release 1?', 'Make a change in Tico', 'Fix the login bug']);
    expect(rows.map((r) => r.getAttribute('href'))).toEqual(['/task/100', '/task/101', null, '/task/1']);
    expect([...page.querySelectorAll('.hl-drop > li')].map((li) => li.className)).toEqual(['', '', '', 'is-after-wait']);
    fireEvent.pointerDown(document.body);
    expect(page.querySelector('.hl-drop')).toBeNull();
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
    // the chat's own chunk loads at the first open, then the strip draws
    await waitFor(() => expect(open.querySelector('.tico-head > .head-status button.as')).toBeTruthy(), { timeout: 5_000 });
    expect(read).toContain('/api/v2/assistant/feed');
    expect(read).toContain('/api/v2/needs-you');
    expect(read.some((p) => p.endsWith('/timeline'))).toBe(true);
  });

  it('opens the picker over a phone DM, keeping its draft and pinning Assistant below Inbox', async () => {
    serve(0, false);
    const container = await show(() => (
      <PhoneCards
        page={<p>Page</p>}
        menu={<p>Menu</p>}
        chat={<textarea aria-label="Draft" defaultValue="Still here" />}
        faces={{ chat: <span>QA</span> }}
        tico={<TicoSheet />}
      />
    ), false, 'room1');
    const mark = screen.getByRole('button', { name: 'Conversations' });
    fireEvent.click(mark);
    const sheet = within(await screen.findByRole('region', { name: 'Threads' }));
    const assistant = sheet.getByRole('button', { name: 'Tico Assistant' });
    expect(assistant.parentElement?.lastElementChild).toBe(assistant);
    expect(assistant.previousElementSibling?.textContent).toContain('Inbox');
    expect(assistant.hasAttribute('aria-current')).toBe(false);
    fireEvent.click(sheet.getByRole('button', { name: 'Archived threads' }));
    fireEvent.click(sheet.getByRole('button', { name: 'Back to conversations' }));
    fireEvent.keyDown(mark, { key: 'Escape' });
    expect(assistant.closest('.th-sheet')?.hasAttribute('inert')).toBe(true);
    expect(container.querySelector('.phone')?.getAttribute('data-card')).toBe('chat');
    expect(screen.getByDisplayValue('Still here')).toBeTruthy();
    fireEvent.click(mark);
    fireEvent.click(assistant);
    expect(container.querySelector('.phone')?.getAttribute('data-card')).toBe('tico');
    expect(assistant.getAttribute('aria-current')).toBe('true');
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
    // Folded, Pause observes existing confirmations only for this thread.
    const pending = (chat: string) => act(() => {
      shown.setQueryData(flowQuery.queryKey, {
        count: 1,
        items: [],
        taskless: [{ id: 'tico_ok:c1', kind: 'tico_ok', conversation_id: chat, message_id: 'm1', line: 'Make a change', since: new Date().toISOString(), snoozable: false }],
      });
    });
    pending('other');
    expect(dot.snapshot().shape).toBe('rest');
    pending('room1');
    await waitFor(() => expect(dot.snapshot().shape).toBe('wait'));
    pending('other');
    await waitFor(() => expect(dot.snapshot().shape).toBe('rest'));
    expect(read).not.toContain('/api/v2/needs-you');
    // Tico's status row in its room: working on a step
    act(() => void shown.setQueryData(waitsQuery('room1').queryKey, { bots: [{ actor: 'bot:assistant', name: 'Tico', state: 'working', detail: 'Reading Finance', message_id: 'm1', run_id: 'r1', since: '2026-10-20T00:00:00Z' }] }));
    await waitFor(() => expect(set).toHaveBeenCalledWith('read'));
    expect(read.filter((p) => p.endsWith('/timeline'))).toEqual([]);
    act(() => fold('open'));
    await waitFor(() => expect(read.filter((p) => p.endsWith('/timeline'))).toHaveLength(1));
    await screen.findByLabelText('Message Tico');
    act(() => fold('fold'));
    // folded again, the chat stays (its place and its box) and reads nothing more
    expect(page.querySelector('[aria-label="Message Tico"]')).toBeTruthy();
    expect(read.filter((p) => p.endsWith('/timeline'))).toHaveLength(1);
  });

  /** The strip's button once Needs you is read. */
  const stripOf = (page: HTMLElement) =>
    waitFor(() => {
      const b = page.querySelector<HTMLButtonElement>('.tico-head button.as');
      expect(b).toBeTruthy();
      return b!;
    });

  it('opens a taskless ask where it waits: a Confirm card at its message in its chat or in place, a hold at its limit', async () => {
    const since = new Date().toISOString();
    serve(0, true, [
      { id: 'tico_ok:q9', kind: 'tico_ok', line: 'Which DSN for production?', since, from_id: 'bot:qa', conversation_id: 'dm1', message_id: 'm-q9' },
      { id: 'notice:usage_limit:ops', kind: 'notice', line: 'Ops: over its daily limit', since, from_id: 'bot:ops', notice: { cause: 'usage_limit', bot: 'ops', period: 'daily' } },
    ]);
    const jumps: string[] = [];
    onTestFinished(onJump('room1', (m) => jumps.push(`room1:${m}`)));
    onTestFinished(onJump('dm1', (m) => jumps.push(`dm1:${m}`)));
    const page = await show(() => <TicoSheet />, false, 'room1');
    fireEvent.click(await stripOf(page));
    expect(dot.snapshot().shape).toBe('wait');
    const rows = () => [...page.querySelectorAll<HTMLElement>('.hl-drop .hl-row')];
    expect(rows().map((r) => [r.querySelector('.hl-line')?.textContent, r.getAttribute('href')])).toEqual([
      ['Make a change in Tico', null],
      ['Which DSN for production?', '/threads/dm1'],
      ['Ops: over its daily limit', '/limits?scope=bot%3Aops&period=daily'],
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
    const row = page.querySelector<HTMLElement>('.hl-drop .hl-row')!;
    row.focus();
    expect(fireEvent.keyDown(row, { key: 'Escape' })).toBe(false); // taken: it goes no further
    expect(page.querySelector('.hl-drop')).toBeNull();
    expect(document.activeElement).toBe(strip);
    // closed, an Escape is anyone else's
    expect(fireEvent.keyDown(strip, { key: 'Escape' })).toBe(true);
    fireEvent.click(strip);
    const box = screen.getByLabelText('Message Tico');
    fireEvent.blur(page.querySelector('.hl-drop .hl-row')!, { relatedTarget: box });
    expect(page.querySelector('.hl-drop')).toBeNull();
    // Escape in the box is the box's: the strip is not open, and does not take focus
    box.focus();
    expect(fireEvent.keyDown(box, { key: 'Escape' })).toBe(true);
    expect(document.activeElement).toBe(box);
  });

  it('shows at most five marks and the rest as +N in the same button, and no strip with nothing waiting or followed', async () => {
    serve(11);
    const page = await show(() => <TicoSheet />, false, 'room1');
    await waitFor(() => expect(page.querySelectorAll('.as .as-dot')).toHaveLength(HEAD_MARKS), { timeout: 5_000 });
    // 12 amber and the followed task's ring: the amber fill the five spots, "+N" counts the other eight
    expect(page.querySelector('.as .as-more')?.textContent).toBe('+8');
    expect(page.querySelector('.as .as-on')).toBeNull();
    cleanup();
    vi.unstubAllGlobals();
    serve(0, false, [], [], false);
    const none = await show(() => <TicoSheet />, false, 'room1');
    await screen.findByLabelText('Message Tico');
    await waitFor(() => expect(none.querySelector('.tico-head .as-box')).toBeTruthy());
    expect(none.querySelector('.tico-head button.as')).toBeNull();
  });

  it('keeps the call after the strip where Tico Meet is set up: the dots, then the phone', async () => {
    serve(2);
    const served = globalThis.fetch;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const path = new URL(String(url), 'http://x').pathname;
      const body = path === '/api/v2/config' ? { features: { tico_meet: true } } : path === '/api/v2/calls/live' ? { calls: [] } : null;
      return body ? new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } }) : served(url, init);
    });
    const page = await show(() => <TicoSheet />, false, 'room1');
    const call = await screen.findByRole('button', { name: 'Call' }, { timeout: 5_000 });
    const strip = await stripOf(page);
    expect(call.closest('.tico-head')).toBe(strip.closest('.tico-head'));
    expect(strip.compareDocumentPosition(call) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    // The older iPhone bridge exposes WebRTC but denies capture. Only the newer bridge can prefer Live.
    vi.stubGlobal('RTCPeerConnection', class {});
    vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: vi.fn() } });
    vi.stubGlobal('tico', { platform: 'ios', calls: {} });
    const power = { available: true, bot: 'assistant', can_turn_on: false, state: 'active', live_voice: true };
    await act(async () => { shown.setQueryData(ticoPowerQuery.queryKey, power); });
    expect(screen.getAllByRole('button', { name: /^(Call|Live)$/ })).toEqual([call]);
    vi.stubGlobal('tico', { platform: 'ios', calls: { liveMicrophone: async () => true } });
    await act(async () => { shown.setQueryData(ticoPowerQuery.queryKey, { ...power, personal_tainted: false }); });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Call' })).not.toBe(call));
    const voice = screen.getByRole('button', { name: 'Call' });
    expect(voice.textContent).toBe('');
    // Keep all three data sources and the recipient discoverable on the icon.
    for (const term of ['microphone audio', 'recent chat', 'Needs you', 'Gemini Live']) {
      expect(voice.title).toContain(term);
    }
    expect(screen.queryByRole('button', { name: 'Live' })).toBeNull();
  });

  it('fits its marks to a narrow head, the rest in +N, at most five however wide', () => {
    expect(marksFor(11, null)).toBe(HEAD_MARKS);
    expect(marksFor(11, 1000)).toBe(HEAD_MARKS);
    expect(marksFor(5, 76)).toBe(5);
    expect(marksFor(3, 60)).toBe(3);
    // 100 px: four marks beside "+7"; never none
    expect(marksFor(11, 100)).toBe(4);
    expect(marksFor(11, 20)).toBe(1);
  });

  /* A reply Tico queued for Ana, waiting on her OK: the send gate asks it as the person and `via` names the Assistant
     that wrote it (backend/task_calls.py). `said` is the chat's timeline (Main, room1, unless `threads` names others);
     `held` answers a request with a promise the test settles, keyed by method and path; a path in `down` answers 503,
     one in `refuse` 403 with its body. */
  function queuedReply({ said = [], threads, held = {}, down = new Set<string>(), refuse = {} }: { said?: object[]; threads?: object[]; held?: Record<string, Promise<unknown>>; down?: Set<string>; refuse?: Record<string, object> } = {}) {
    const sent: { url: string; body: unknown }[] = [];
    const reply = { requirement_id: 'rs', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:s9'], asked_by: 'human:ana', via: 'bot:assistant' };
    const title = 'Send: Re: Invoice 42 → Dana Price <dana@customer.example>';
    const task = { id: 't9', number: 90, title, status: 'open', version: 2, pipeline_id: 'general', owner_id: 'human:ana', children: [], relations: {}, to_leave: [reply], email_send: { id: 's9', state: 'waiting_approval' } };
    const item = { id: 't9:rs', kind: 'ask', task_id: 't9', requirement_id: 'rs', line: 'Send this email?', since: new Date().toISOString(), task: { id: 't9', number: 90, title, pipeline_id: 'general', stage_id: 'todo', owner_id: 'human:ana' }, ask: reply };
    const send = { id: 's9', subject: 'Re: Invoice 42', mailbox: 'ana@acme.example', task_id: 't9', state: 'waiting_approval', recipients: ['Dana Price <dana@customer.example>'], attachments: [] };
    const preview = { send, to: ['Dana Price <dana@customer.example>'], cc: [], bcc: [], body: 'Thanks, the contract comes Friday.', bodies: [], preview_complete: true, shown_hash: 'h-s9' };
    const grant = { requirement_id: 'rs', subject: 'email_send:s9', content: {}, shown_hash: 'h-grant-rs', standing: 'waiting', task_id: 't9' };
    const replies: Record<string, unknown> = {
      '/api/v2/needs-you': { items: [item], next: null },
      '/api/v2/tasks/t9': { task },
      '/api/v2/oks/rs': grant,
      '/api/v2/email/sends/s9': preview,
      '/api/v2/tasks/t9/asks/rs/ok': { answer_id: 'a1', task: { ...task, to_leave: [{ ...reply, met: true, may: [] }] } },
      '/api/v2/assistant/feed': { tz: 'UTC', days: [], blockers: [] },
      '/api/v2/tasks': { tasks: [], next_after: null },
    };
    if (threads) replies['/api/v2/assistant/threads'] = { threads, next_cursor: null };
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const path = new URL(String(url), 'http://x').pathname;
      const method = init?.method ?? 'GET';
      if (method !== 'GET') sent.push({ url: path, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      await held[`${method} ${path}`];
      const no = refuse[path];
      if (no) return new Response(JSON.stringify(no), { status: 403, headers: { 'Content-Type': 'application/json' } });
      if (down.has(path)) return new Response(JSON.stringify({ error: { code: 'unavailable', detail: 'try again' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
      const body = replies[path] ?? (path.endsWith('/timeline') ? { messages: said, next_cursor: null } : {});
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    return sent;
  }

  it('shows a reply it queued for the person in its own chat, naming who it reaches, and sends it on their OK there', async () => {
    // No message of the chat links its task.
    const sent = queuedReply();
    await show(() => <TicoSheet />, false, 'room1');
    const dock = await screen.findByRole('region', { name: 'Waiting approval' });
    expect(dock.textContent).toContain('Send email to Dana Price');
    fireEvent.click(within(dock).getByRole('button', { name: 'Review & send' }));
    const shownEmail = await screen.findByRole('region', { name: 'Email approval preview' });
    expect(await within(shownEmail).findByText('Dana Price <dana@customer.example>')).toBeTruthy();
    const ok = within(shownEmail).getByRole('button', { name: /OK.*Send email/ });
    await waitFor(() => expect((ok as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(ok);
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/tasks/t9/asks/rs/ok', body: { shown_hash: 'h-s9' } }));
  });

  it('takes the queued reply off a thread while it is archived, as its box is, and pins it again where the chat goes', async () => {
    let answer = () => {};
    const archiving = new Promise<void>((done) => (answer = done));
    const other = { id: 'th2', title: 'Invoice 42', created_at: new Date().toISOString() };
    queuedReply({ threads: [{ id: 'room1', title: 'Main', main: true }, other], held: { 'PATCH /api/v2/threads/th2': archiving } });
    setOpenNow('th2');
    onTestFinished(() => setOpenNow(null));
    const page = await show(() => <TicoSheet />, false, 'room1');
    expect((await screen.findByRole('region', { name: 'Waiting approval' })).textContent).toContain('Send email to Dana Price');
    expect(page.querySelector('.th-title')?.textContent).toBe('Invoice 42');
    let gone!: Promise<void>;
    act(() => {
      gone = archive(other);
    });
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Waiting approval' })).toBeNull());
    expect(screen.queryByRole('button', { name: 'Review & send' })).toBeNull();
    await act(async () => {
      answer();
      await gone;
    });
    // it went to Main, and the card with it
    await waitFor(() => expect(page.querySelector('.th-title')?.textContent).toBe('Tico'));
    expect((await screen.findByRole('region', { name: 'Waiting approval' })).textContent).toContain('Send email to Dana Price');
  });

  it('shows a queued reply once when its message links the task: pinned over the box, the message keeping its words', async () => {
    const said = [{ id: 'm1', seq: 1, sender_id: 'bot:assistant', sender_name: 'Tico', body: 'I wrote it: [Re: Invoice 42](/tasks/general/90).', created_at: new Date().toISOString() }];
    // jsdom lays nothing out: a box tall enough for the chat's virtual list to draw its rows
    const tall = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(600);
    const row = vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(35);
    onTestFinished(() => {
      tall.mockRestore();
      row.mockRestore();
    });
    queuedReply({ said });
    await show(() => <TicoSheet />, false, 'room1');
    const words = await screen.findByText('Re: Invoice 42');
    const dock = await screen.findByRole('region', { name: 'Waiting approval' });
    expect(dock.textContent).toContain('Send email to Dana Price');
    // the card under a message that links an OK reads that OK's preview: let it draw what it would, then count
    await waitFor(() => expect(shown.isFetching()).toBe(0));
    expect(words.closest('a')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Review & send' })).toHaveLength(1);
  });

  /** Tico's message linking the queued reply's task, drawn as the chat's virtual list draws its rows. */
  function linkingMessage() {
    // jsdom lays nothing out: a box tall enough for the chat's virtual list to draw its rows
    const tall = vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(600);
    const row = vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(35);
    onTestFinished(() => {
      tall.mockRestore();
      row.mockRestore();
    });
    return [{ id: 'm1', seq: 1, sender_id: 'bot:assistant', sender_name: 'Tico', body: 'I wrote it: [Re: Invoice 42](/tasks/general/90).', created_at: new Date().toISOString() }];
  }

  it('keeps the card under the message while the pinned one cannot read its task, and hands over once it can', async () => {
    const down = new Set(['/api/v2/tasks/t9']);
    queuedReply({ said: linkingMessage(), down });
    await show(() => <TicoSheet />, false, 'room1');
    const words = await screen.findByText('Re: Invoice 42');
    // the OK still waits: the message keeps the card that opens its task
    expect(await screen.findByText('Review and approve')).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Waiting approval' })).toBeNull();
    down.clear();
    await act(() => shown.invalidateQueries({ queryKey: taskDetailQuery('t9').queryKey }));
    expect((await screen.findByRole('region', { name: 'Waiting approval' })).textContent).toContain('Send email to Dana Price');
    await waitFor(() => expect(screen.queryByText('Review and approve')).toBeNull());
    await waitFor(() => expect(shown.isFetching()).toBe(0));
    expect(words.isConnected).toBe(true);
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Review & send' })).toHaveLength(1);
  });

  it('takes the card from under a message it already showed once Tico is known and pins it, on the same message', async () => {
    queuedReply({ said: linkingMessage() });
    await show(() => <TicoSheet />, false, 'room1', '');
    const words = await screen.findByText('Re: Invoice 42');
    // Tico not known yet (its info has no bot): no dock, so the message's own card gives the OK
    expect(await screen.findByRole('button', { name: 'Approve' })).toBeTruthy();
    act(() => {
      shown.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant', can_turn_on: false, state: 'active' });
    });
    expect((await screen.findByRole('region', { name: 'Waiting approval' })).textContent).toContain('Send email to Dana Price');
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull());
    expect(words.isConnected).toBe(true);
    expect(screen.getAllByRole('button', { name: 'Review & send' })).toHaveLength(1);
  });

  it('keeps a refusal in the card under the message when the dock takes the OK while that answer was on its way', async () => {
    let answer = () => {};
    const onItsWay = new Promise<void>((done) => (answer = done));
    const path = '/api/v2/tasks/t9/asks/rs/ok';
    const sent = queuedReply({ said: linkingMessage(), held: { [`POST ${path}`]: onItsWay }, refuse: { [path]: { error: { code: 'not_allowed', detail: 'not_allowed' } } } });
    // the app's cache: an answer takes its OK out of Needs you there, and puts it back there when refused
    onTestFinished(() => queryClient.clear());
    await show(() => <TicoSheet />, false, 'room1', '', queryClient);
    const approve = await screen.findByRole('button', { name: 'Approve' });
    await waitFor(() => expect((approve as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(approve);
    await waitFor(() => expect(sent.map((r) => r.url)).toContain(path));
    // Tico becomes known while the answer is out: the dock may pin the OK once it is back in Needs you
    act(() => {
      shown.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant', can_turn_on: false, state: 'active' });
    });
    await act(async () => {
      answer();
      await onItsWay;
    });
    // refused: the OK waits again, pinned, and the card it was answered from says why
    expect(await screen.findByText('You can’t do that on this task')).toBeTruthy();
    expect(await screen.findByRole('region', { name: 'Waiting approval' })).toBeTruthy();
    // and only the dock offers it again
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Review & send' })).toHaveLength(1);
  });

  it('drops a refusal kept under the message once its OK is answered, though the task asks another', async () => {
    let answer = () => {};
    const onItsWay = new Promise<void>((done) => (answer = done));
    const path = '/api/v2/tasks/t9/asks/rs/ok';
    queuedReply({ said: linkingMessage(), held: { [`POST ${path}`]: onItsWay }, refuse: { [path]: { error: { code: 'not_allowed', detail: 'not_allowed' } } } });
    onTestFinished(() => queryClient.clear());
    await show(() => <TicoSheet />, false, 'room1', '', queryClient);
    const approve = await screen.findByRole('button', { name: 'Approve' });
    await waitFor(() => expect((approve as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(approve);
    act(() => {
      shown.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant', can_turn_on: false, state: 'active' });
    });
    await act(async () => {
      answer();
      await onItsWay;
    });
    expect(await screen.findByText('You can’t do that on this task')).toBeTruthy();
    await screen.findByRole('region', { name: 'Waiting approval' });
    // answered elsewhere; the same task now asks a second OK, which the dock pins
    act(() => {
      shown.setQueryData(flowQuery.queryKey, (f) => f && { ...f, approvals: f.approvals?.map((a) => ({ ...a, ask: { ...a.ask, requirement: 'rs2' } })) });
      shown.setQueryData(taskDetailQuery('t9').queryKey, (d) => {
        const rs = d?.to_leave?.[0];
        return d && rs && { ...d, to_leave: [{ ...rs, met: true, may: [] }, { ...rs, requirement_id: 'rs2' }] };
      });
    });
    await waitFor(() => expect(screen.queryByText('You can’t do that on this task')).toBeNull());
    // the first OK taken back (Undo): it waits again, the dock's alone, without the refusal from before it was answered
    act(() => {
      shown.setQueryData(flowQuery.queryKey, (f) => f && { ...f, approvals: f.approvals?.map((a) => ({ ...a, ask: { ...a.ask, requirement: 'rs' } })) });
      shown.setQueryData(taskDetailQuery('t9').queryKey, (d) => {
        const rs = d?.to_leave?.[1];
        return d && rs && { ...d, to_leave: [{ ...rs, requirement_id: 'rs' }] };
      });
    });
    await waitFor(() => expect(shown.isFetching()).toBe(0));
    expect(await screen.findByRole('region', { name: 'Waiting approval' })).toBeTruthy();
    expect(screen.queryByText('You can’t do that on this task')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
  });

  it('keeps a refusal under the message while its OK waits again, though another OK of its task is listed first', async () => {
    let answer = () => {};
    const onItsWay = new Promise<void>((done) => (answer = done));
    const path = '/api/v2/tasks/t9/asks/rs/ok';
    queuedReply({ said: linkingMessage(), held: { [`POST ${path}`]: onItsWay }, refuse: { [path]: { error: { code: 'not_allowed', detail: 'not_allowed' } } } });
    onTestFinished(() => queryClient.clear());
    await show(() => <TicoSheet />, false, 'room1', '', queryClient);
    const approve = await screen.findByRole('button', { name: 'Approve' });
    await waitFor(() => expect((approve as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(approve);
    act(() => {
      shown.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant', can_turn_on: false, state: 'active' });
    });
    await act(async () => {
      answer();
      await onItsWay;
    });
    expect(await screen.findByText('You can’t do that on this task')).toBeTruthy();
    await screen.findByRole('region', { name: 'Waiting approval' });
    // the task asks a second OK too, listed before the refused one, which still waits
    act(() => {
      shown.setQueryData(taskDetailQuery('t9').queryKey, (d) => {
        const rs = d?.to_leave?.[0];
        return d && rs && { ...d, to_leave: [{ ...rs, requirement_id: 'rs2' }, rs] };
      });
      shown.setQueryData(flowQuery.queryKey, (f) => {
        const rs = f?.approvals?.[0];
        return f && rs && { ...f, approvals: [{ ...rs, ask: { ...rs.ask, requirement: 'rs2' } }, rs] };
      });
    });
    await waitFor(() => expect(shown.isFetching()).toBe(0));
    expect(screen.getByText('You can’t do that on this task')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
  });

  it('keeps a refusal under the message while its OK waits in the dock, though another bot asks an OK of its task first', async () => {
    let answer = () => {};
    const onItsWay = new Promise<void>((done) => (answer = done));
    const path = '/api/v2/tasks/t9/asks/rs/ok';
    queuedReply({ said: linkingMessage(), held: { [`POST ${path}`]: onItsWay }, refuse: { [path]: { error: { code: 'not_allowed', detail: 'not_allowed' } } } });
    onTestFinished(() => queryClient.clear());
    await show(() => <TicoSheet />, false, 'room1', '', queryClient);
    const approve = await screen.findByRole('button', { name: 'Approve' });
    await waitFor(() => expect((approve as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(approve);
    act(() => {
      shown.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant', can_turn_on: false, state: 'active' });
    });
    await act(async () => {
      answer();
      await onItsWay;
    });
    expect(await screen.findByText('You can’t do that on this task')).toBeTruthy();
    const dock = await screen.findByRole('region', { name: 'Waiting approval' });
    // another bot asks an OK of the same task, listed first: the dock leaves it to the message's own card
    act(() => {
      shown.setQueryData(flowQuery.queryKey, (f) => {
        const rs = f?.approvals?.[0];
        return f && rs && { ...f, approvals: [{ ...rs, ask: { ...rs.ask, requirement: 'rx', by: 'bot:other', line: 'Publish the page?' } }, rs] };
      });
    });
    await waitFor(() => expect(shown.isFetching()).toBe(0));
    expect(screen.getByText('You can’t do that on this task')).toBeTruthy();
    expect(within(dock).getAllByRole('button', { name: 'Review & send' })).toHaveLength(1);
  });

  it('lets the dock alone offer an OK that comes back after it was approved under the message (Undo)', async () => {
    const path = '/api/v2/tasks/t9/asks/rs/ok';
    const sent = queuedReply({ said: linkingMessage() });
    onTestFinished(() => queryClient.clear());
    await show(() => <TicoSheet />, false, 'room1', '', queryClient);
    // Tico not known yet: the message's own card gives the OK, and it is approved there
    const approve = await screen.findByRole('button', { name: 'Approve' });
    await waitFor(() => expect((approve as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(approve);
    await waitFor(() => expect(sent.map((r) => r.url)).toContain(path));
    // Tico becomes known; the OK waits again (taken back), read afresh: the dock pins it
    act(() => {
      shown.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant', can_turn_on: false, state: 'active' });
    });
    await act(async () => {
      for (const queryKey of [['flow'], taskDetailQuery('t9').queryKey, ['email-send-state', 's9']]) await shown.invalidateQueries({ queryKey });
    });
    expect(await screen.findByRole('region', { name: 'Waiting approval' })).toBeTruthy();
    await waitFor(() => expect(shown.isFetching()).toBe(0));
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Review & send' })).toHaveLength(1);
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

  it('offers a way back to Providers only to the owner who skipped AI', () => {
    const view = render(<TicoOff canTurnOn skippedAI />);
    expect(screen.getByRole('link', { name: 'Connect your AI' }).getAttribute('href')).toBe('/settings/providers');
    expect(screen.getByRole('button', { name: 'Turn on Assistant' })).toBeTruthy();
    view.rerender(<TicoOff canTurnOn skippedAI={false} />);
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.getByRole('button', { name: 'Turn on' })).toBeTruthy();
  });

  it.each([true, false])('gives an invited teammate the task list without owner actions (skipped AI: %s)', (skippedAI) => {
    render(<TicoOff canTurnOn={false} skippedAI={skippedAI} />);
    expect(screen.getByRole('link', { name: 'Open Tasks' }).getAttribute('href')).toBe('/tasks');
    expect(screen.queryByRole('link', { name: 'Connect your AI' })).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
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

describe('tapping an Assistant thread name renames it in place', () => {
  it('renames an existing Assistant thread on Enter and cancels on Escape; Main stays fixed', async () => {
    const patches: { url: string; body: unknown }[] = [];
    let currentTitle = 'Invoice 42';
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const path = new URL(String(url), location.origin).pathname;
      if (init?.method === 'PATCH') {
        const body = JSON.parse(String(init.body)) as { title: string };
        patches.push({ url: path, body });
        currentTitle = body.title;
        return new Response(JSON.stringify({ id: 'th2', title: currentTitle }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (path === '/api/v2/assistant/feed') {
        return new Response(JSON.stringify({ tz: 'UTC', days: [], blockers: [] }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (path === '/api/v2/assistant/threads') {
        return new Response(JSON.stringify({ threads: [{ id: 'room1', title: 'Main', main: true }, { id: 'th2', title: currentTitle }] }), {
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ messages: [], has_more: false, tasks: [], items: [] }), { headers: { 'Content-Type': 'application/json' } });
    });
    setOpenNow('th2');
    onTestFinished(() => {
      setOpenNow(null);
      queryClient.clear();
      vi.unstubAllGlobals();
    });
    const page = await show(() => <TicoSheet />, false, 'room1', 'assistant', queryClient);
    const btn = await waitFor(() => {
      const el = page.querySelector<HTMLButtonElement>('button.th-title.is-editable');
      expect(el?.textContent).toBe('Invoice 42');
      return el!;
    });
    // Escape cancels without saving
    fireEvent.click(btn);
    const firstBox = screen.getByRole('textbox', { name: 'Thread name' }) as HTMLInputElement;
    fireEvent.change(firstBox, { target: { value: 'Discarded' } });
    fireEvent.keyDown(firstBox, { key: 'Escape' });
    expect(patches).toHaveLength(0);
    expect(page.querySelector('.th-title')?.textContent).toBe('Invoice 42');

    // Enter saves the new title via PATCH /api/v2/threads/th2
    fireEvent.click(page.querySelector('button.th-title.is-editable')!);
    const box = screen.getByRole('textbox', { name: 'Thread name' }) as HTMLInputElement;
    fireEvent.change(box, { target: { value: 'Q4 invoices' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(patches).toEqual([{ url: '/api/v2/threads/th2', body: { title: 'Q4 invoices' } }]));
    await waitFor(() => expect(page.querySelector('.th-title')?.textContent).toBe('Q4 invoices'));

    // Switching back to Main renders a non-editable span
    act(() => setOpenNow(null));
    await waitFor(() => expect(page.querySelector('span.th-title')?.textContent).toBe('Tico'));
    expect(page.querySelector('button.th-title.is-editable')).toBeNull();
  });

  it('lets you name New thread in place before sending the first message', async () => {
    vi.stubGlobal('fetch', async (url: string) => {
      const path = new URL(String(url), location.origin).pathname;
      if (path === '/api/v2/assistant/feed') {
        return new Response(JSON.stringify({ tz: 'UTC', days: [], blockers: [] }), { headers: { 'Content-Type': 'application/json' } });
      }
      if (path === '/api/v2/assistant/threads') {
        return new Response(JSON.stringify({ threads: [{ id: 'room1', title: 'Main', main: true }] }), { headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ messages: [], has_more: false, tasks: [], items: [] }), { headers: { 'Content-Type': 'application/json' } });
    });
    setOpenNow(NEW);
    setNewThreadTitle('');
    onTestFinished(() => {
      setOpenNow(null);
      setNewThreadTitle('');
      vi.unstubAllGlobals();
    });
    const page = await show(() => <TicoSheet />, false, 'room1');
    const btn = await waitFor(() => {
      const el = page.querySelector<HTMLButtonElement>('button.th-title.is-editable');
      expect(el?.textContent).toBe('New thread');
      return el!;
    });
    fireEvent.click(btn);
    const box = screen.getByRole('textbox', { name: 'Thread name' }) as HTMLInputElement;
    expect(box.placeholder).toBe('New thread');
    fireEvent.change(box, { target: { value: 'Board prep' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(newThreadTitleNow()).toBe('Board prep');
    await waitFor(() => expect(page.querySelector('button.th-title.is-editable')?.textContent).toBe('Board prep'));
  });
});
