import { notifyManager, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot, actionsCatalog, loadAllActions } from '@/actions';
import { run } from '@/actions/run';
import { queryClient } from '@/data';
import { Diagnostics } from './Diagnostics';
import { browserFailures, noteFailure } from './failures';
import { setSupportOpen, supportOpen } from './open';
import type * as Failures from './failures';
import { sendToSupport, ticketsQuery, type SupportList } from './queries';
import { SupportChat } from './SupportChat';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
// No browser failures unless a test notes one: they stay for the module's life, and with any the preview is a capture.
vi.mock('./failures', async (importOriginal) => ({ ...(await importOriginal<typeof Failures>()), browserFailures: vi.fn(() => []) }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const at = (min: number) => new Date(new Date().setHours(12, min, 0, 0)).toISOString();
const OPEN: SupportList = {
  enabled: true,
  unread: 1,
  tickets: [
    {
      id: 't1',
      status: 'answered',
      message: 'Labels fail since this morning',
      created_at: at(1),
      unread: 1,
      messages: [{ id: 1, from: 'staff', body: 'We see it. Try the new key.', created_at: at(2) }],
    },
  ],
};
const CLOSED: SupportList = { enabled: true, unread: 0, tickets: [{ ...OPEN.tickets[0]!, status: 'closed', unread: 0 }] };

type Reply = { status: number; body: unknown };
let calls: { url: string; method: string; body: unknown; key: string | null }[] = [];
let list: SupportList = OPEN;
let reply: (url: string, method: string) => Reply | undefined = () => undefined;
const posts = () => calls.filter((c) => c.method !== 'GET' && !c.url.endsWith('/refresh'));

function serve() {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ url, method, body, key: new Headers(init?.headers).get('Idempotency-Key') });
    const r: Reply = reply(url, method) ??
      (url === '/api/v2/support/tickets' || url.endsWith('/refresh')
        ? { status: 200, body: list }
        : url === '/api/v2/support/compose'
          ? { status: 200, body: { email: 'ana@example.test', version: '0.6.30', install_id: 'i1' } }
          : url === '/api/v2/config'
            ? { status: 200, body: { company_name: 'Fernhill Test' } }
            : url === '/api/v2/me'
              ? { status: 200, body: { actor: 'human:p1', email: 'ana@example.test', role: 'member' } }
              : url.endsWith('/read')
                ? { status: 200, body: { ...list.tickets[0], unread: 0 } }
                : { status: 200, body: { id: 't2', status: 'open', message: body?.message ?? '', created_at: at(5), unread: 0, messages: [] } });
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show() {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        <SupportChat />
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

const say = async (text: string) => {
  const box = await screen.findByRole('textbox', { name: 'Message Tico support' });
  fireEvent.change(box, { target: { value: text } });
  fireEvent.keyDown(box, { key: 'Enter' });
};

/* jsdom lays nothing out: every box 300 tall and every row 50, so the virtual list draws its rows. */
const layout: Record<string, PropertyDescriptor> = {
  clientHeight: { get: () => 300 },
  clientWidth: { get: () => 400 },
  offsetHeight: { get: () => 50 },
};
const saved = Object.keys(layout).map((k) => [k, Object.getOwnPropertyDescriptor(HTMLElement.prototype, k)] as const);
beforeAll(() => {
  notifyManager.setScheduler((cb) => cb());
  for (const [k, d] of Object.entries(layout)) Object.defineProperty(HTMLElement.prototype, k, { configurable: true, ...d });
});
afterAll(() => {
  for (const [k, d] of saved) if (d) Object.defineProperty(HTMLElement.prototype, k, d);
    else delete (HTMLElement.prototype as unknown as Record<string, unknown>)[k];
});
beforeEach(() => {
  calls = [];
  list = OPEN;
  reply = () => undefined;
  serve();
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
  vi.mocked(browserFailures).mockReset();
});

describe('Tico support', () => {
  it('draws the tickets as one conversation and reads the reply', async () => {
    show();
    expect(await screen.findByText('We see it. Try the new key.')).toBeTruthy();
    expect(screen.getByText('Labels fail since this morning')).toBeTruthy();
    expect(calls.some((c) => c.method === 'GET' && c.url === '/api/v2/support/tickets')).toBe(true);
    await waitFor(() => expect(posts().map((c) => c.url)).toContain('/api/v2/support/tickets/t1/read'));
  });

  it('keeps a fast answer below the opening question while interleaving other tickets', async () => {
    const question = new Date(Date.parse(at(1)) + 750).toISOString();
    list = {
      ...OPEN,
      unread: 0,
      tickets: [
        { ...CLOSED.tickets[0]!, id: 't2', message: 'Another question', created_at: at(2), messages: [] },
        { ...CLOSED.tickets[0]!, message: 'Where is my plan?', created_at: question, messages: [
          { id: 1, from: 'staff', body: 'Open Tasks', created_at: at(1) },
          { id: 2, from: 'person', body: 'Found it', created_at: at(3) },
        ] },
      ],
    };
    show();
    await screen.findByText('Found it');
    const log = screen.getByRole('log').textContent!;
    expect(log).toMatch(/Where is my plan\?[\s\S]*Open Tasks[\s\S]*Another question[\s\S]*Found it/);
  });

  it('names who wrote each reply: Tico AI, a person on the team, or the team when support did not say', async () => {
    list = {
      ...OPEN,
      tickets: [{ ...OPEN.tickets[0]!, messages: [
        { id: 1, from: 'staff', by: 'ai', body: 'An answer from the AI', created_at: at(2) },
        { id: 2, from: 'staff', by: 'human', body: 'Chris here, looking now', created_at: at(3) },
        { id: 3, from: 'staff', body: 'An older reply', created_at: at(4) },
      ] }],
    };
    show();
    const said = async (body: string) => {
      const row = (await screen.findByText(body)).closest('.msg');
      expect(row).toBeTruthy();
      return row!;
    };
    expect((await said('An answer from the AI')).textContent).toContain('Tico AI');
    expect((await said('Chris here, looking now')).textContent).toContain('Tico team');
    const older = await said('An older reply');
    expect(older.textContent).toContain('Tico support');
    expect(older.textContent).not.toContain('Tico team');
  });

  it('its × closes the popover', async () => {
    setSupportOpen(true);
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Close' }));
    await waitFor(() => expect(supportOpen()).toBe(false));
  });

  it('sends to the open ticket @s1123', async () => {
    show();
    await screen.findByText('We see it. Try the new key.');
    await say('Pasted the new key');
    expect(screen.getByText('Pasted the new key')).toBeTruthy();
    await waitFor(() => expect(posts().find((c) => c.url.endsWith('/messages'))).toBeTruthy());
    const sent = posts().find((c) => c.url.endsWith('/messages'))!;
    expect(sent.url).toBe('/api/v2/support/tickets/t1/messages');
    expect(sent.body).toEqual({ message: 'Pasted the new key', diagnostics: '' });
  });

  it('starts a new ticket when none is open, with the reply email and a key @s1123', async () => {
    list = CLOSED;
    show();
    await screen.findByText('We see it. Try the new key.');
    await waitFor(() => expect(calls.some((c) => c.url === '/api/v2/support/compose')).toBe(true));
    await say('Another question');
    await waitFor(() => expect(posts().find((c) => c.url === '/api/v2/support/tickets')).toBeTruthy());
    const made = posts().find((c) => c.url === '/api/v2/support/tickets')!;
    expect(made.body).toEqual({ message: 'Another question', email: 'ana@example.test', include_ids: true, diagnostics: '' });
    expect(made.key).toMatch(/.{8,}/);
  });

  it('a refused follow-up starts a new ticket once, under the same key', async () => {
    reply = (url) => (url.endsWith('/messages') ? { status: 409, body: { error: { code: 'support_closed', detail: 'Closed' } } } : undefined);
    show();
    await screen.findByText('We see it. Try the new key.');
    await say('Still failing');
    await waitFor(() => expect(posts().find((c) => c.url === '/api/v2/support/tickets')).toBeTruthy());
    const first = posts().find((c) => c.url.endsWith('/messages'))!;
    const made = posts().find((c) => c.url === '/api/v2/support/tickets')!;
    expect(made.key).toBe(`${first.key}-new`);
    expect(made.body).toMatchObject({ message: 'Still failing' });
  });

  it('a refused send stays in the list as not sent', async () => {
    reply = (url) => (url.endsWith('/messages') ? { status: 422, body: { error: { code: 'validation', detail: 'Too long' } } } : undefined);
    show();
    await screen.findByText('We see it. Try the new key.');
    await say('Hello');
    expect(await screen.findByText('Not sent. Too long')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeTruthy();
  });

  it('keeps a later reply available to retry when an earlier reply finishes first', async () => {
    const ticket = OPEN.tickets[0]!;
    queryClient.setQueryData(ticketsQuery.queryKey, OPEN);
    let finishFirst!: (response: Response) => void;
    let finishSecond!: (response: Response) => void;
    const first = new Promise<Response>((resolve) => (finishFirst = resolve));
    const second = new Promise<Response>((resolve) => (finishSecond = resolve));
    vi.stubGlobal('fetch', vi.fn().mockReturnValueOnce(first).mockReturnValueOnce(second));
    const sent = sendToSupport({ message: 'First reply', to: ticket.id, key: 'first' });
    const failed = sendToSupport({ message: 'Second reply', to: ticket.id, key: 'second' });

    finishFirst(Response.json({
      ...ticket,
      messages: [...(ticket.messages ?? []), { id: 2, from: 'person', body: 'First reply', created_at: at(3) }],
    }));
    await sent;
    const refused = expect(failed).rejects.toMatchObject({ status: 422 });
    finishSecond(Response.json({ error: { code: 'validation', detail: 'Too long' } }, { status: 422 }));
    await refused;

    expect(queryClient.getQueryData(ticketsQuery.queryKey)?.tickets[0]?.messages).toEqual(expect.arrayContaining([
      expect.objectContaining({ body: 'First reply' }),
      expect.objectContaining({ body: 'Second reply', pending: 'failed' }),
    ]));
  });

  it('shows starters when there is nothing yet, and says when support is off', async () => {
    list = { enabled: true, unread: 0, tickets: [] };
    show();
    expect(await screen.findByRole('button', { name: 'An agent is stuck' })).toBeTruthy();
    queryClient.setQueryData(['support', 'tickets'], { enabled: false, unread: 0, tickets: [] });
    expect(await screen.findByText('Tico support is off on this server')).toBeTruthy();
  });

  it('offers setup help on a server the company runs, and the bill on one Tico hosts', async () => {
    list = { enabled: true, unread: 0, tickets: [] };
    queryClient.setQueryData(['config'], { company_name: 'Acme', hosted: '' });
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Help me set up my server' }));
    expect(((await screen.findByRole('textbox', { name: 'Message Tico support' })) as HTMLTextAreaElement).value).toBe('Help me set up my server');
    expect(screen.queryByRole('button', { name: 'A question about my bill' })).toBeNull();
    act(() => {
      queryClient.setQueryData(['config'], { company_name: 'Acme', hosted: 'invited' });
    });
    expect(await screen.findByRole('button', { name: 'A question about my bill' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Help me set up my server' })).toBeNull();
  });
});

describe('Tico support › images', () => {
  const PNG = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3]);
  const base64 = (bytes: Uint8Array) => btoa(String.fromCharCode(...bytes));
  const attach = async (...files: File[]) => {
    await screen.findByRole('textbox', { name: 'Message Tico support' });
    const input = document.querySelector<HTMLInputElement>('.chat-foot input[type="file"]')!;
    expect(input.accept).toBe('image/png,image/jpeg,image/webp,image/gif');
    fireEvent.change(input, { target: { files } });
  };

  it('an image goes with the message to the open ticket, as base64, its name cut to 200', async () => {
    show();
    await screen.findByText('We see it. Try the new key.');
    await attach(new File([PNG], `${'a'.repeat(240)}.png`, { type: 'image/png' }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(posts().find((c) => c.url.endsWith('/messages'))).toBeTruthy());
    expect(posts().find((c) => c.url.endsWith('/messages'))!.body).toEqual({
      message: '',
      diagnostics: '',
      images: [{ name: 'a'.repeat(200), type: 'image/png', data: base64(PNG) }],
    });
  });

  it('a new conversation goes in words first, its images after as a message of their own', async () => {
    list = CLOSED;
    reply = (url, method) =>
      url === '/api/v2/support/tickets' && method === 'POST'
        ? { status: 200, body: { id: 't2', status: 'open', message: 'Image attached', created_at: at(5), unread: 0, messages: [] } }
        : undefined;
    show();
    await screen.findByText('We see it. Try the new key.');
    await waitFor(() => expect(calls.some((c) => c.url === '/api/v2/support/compose')).toBe(true));
    await attach(new File([PNG], 'shot.png', { type: 'image/png' }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(posts().find((c) => c.url.endsWith('/t2/messages'))).toBeTruthy());
    const made = posts().find((c) => c.url === '/api/v2/support/tickets')!;
    const images = posts().find((c) => c.url.endsWith('/t2/messages'))!;
    expect(made.body).toEqual({ message: 'Image attached', email: 'ana@example.test', include_ids: true, diagnostics: '' });
    expect(images.body).toEqual({ message: '', diagnostics: '', images: [{ name: 'shot.png', type: 'image/png', data: base64(PNG) }] });
    expect(images.key).toBe(`${made.key}-images`);
  });

  it('images that fail after their ticket was filed wait as not sent, and Retry sends only them', async () => {
    list = CLOSED;
    let busy = true;
    reply = (url, method) =>
      url === '/api/v2/support/tickets' && method === 'POST'
        ? { status: 200, body: { id: 't2', status: 'open', message: 'Image attached', created_at: at(5), unread: 0, messages: [] } }
        : url.endsWith('/t2/messages') && busy
          ? { status: 429, body: { error: { code: 'support_busy', detail: 'Too many requests just now. Try again later.', retryable: true } } }
          : undefined;
    show();
    await screen.findByText('We see it. Try the new key.');
    await attach(new File([PNG], 'shot.png', { type: 'image/png' }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('Images not sent. Too many requests just now.')).toBeTruthy();
    // the box is clear: the images wait in the chat, a bubble of their own
    expect(screen.queryByRole('button', { name: 'Remove shot.png' })).toBeNull();
    expect(document.querySelector('.bubble.sup-only img')).toBeTruthy();
    busy = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(posts().filter((c) => c.url.endsWith('/t2/messages'))).toHaveLength(2));
    const [first, again] = posts().filter((c) => c.url.endsWith('/t2/messages'));
    expect(again!.key).toBe(first!.key);
    expect(again!.body).toEqual(first!.body);
    expect(posts().filter((c) => c.url === '/api/v2/support/tickets')).toHaveLength(1);
  });

  it('a send with images that fails keeps its words and images in the box, with the reason', async () => {
    reply = (url) =>
      url.endsWith('/messages') ? { status: 422, body: { error: { code: 'images_rejected', detail: 'Tico support could not take those images.' } } } : undefined;
    show();
    await screen.findByText('We see it. Try the new key.');
    await attach(new File([PNG], 'shot.png', { type: 'image/png' }));
    const box = screen.getByRole('textbox', { name: 'Message Tico support' });
    fireEvent.change(box, { target: { value: 'The label' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('Not sent. Tico support could not take those images.')).toBeTruthy();
    await waitFor(() => expect((box as HTMLTextAreaElement).readOnly).toBe(false));
    expect((box as HTMLTextAreaElement).value).toBe('The label');
    expect(screen.getByRole('button', { name: 'Remove shot.png' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it('an image that cannot be read keeps the box as it was', async () => {
    const read = vi.spyOn(FileReader.prototype, 'readAsDataURL').mockImplementation(function (this: FileReader) {
      this.onerror?.(new ProgressEvent('error') as ProgressEvent<FileReader>);
    });
    show();
    await screen.findByText('We see it. Try the new key.');
    await attach(new File([PNG], 'shot.png', { type: 'image/png' }));
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('Not sent. Could not read the image.')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Remove shot.png' })).toBeTruthy();
    expect(posts().filter((c) => !c.url.endsWith('/read'))).toHaveLength(0);
    read.mockRestore();
  });

  it('a file that is not an image is refused with a note, and nothing is sent', async () => {
    show();
    await screen.findByText('We see it. Try the new key.');
    await attach(new File(['hello'], 'notes.txt', { type: 'text/plain' }));
    expect(await screen.findByText('Images only: PNG, JPEG, WebP or GIF, up to 4 of 5 MB each')).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Send' }) as HTMLButtonElement).disabled).toBe(true);
    // over 5 MB, and a fifth image: left out the same way
    await attach(new File([new Uint8Array(5 * 1024 * 1024 + 1)], 'big.png', { type: 'image/png' }));
    expect((screen.getByRole('button', { name: 'Send' }) as HTMLButtonElement).disabled).toBe(true);
    expect(posts().filter((c) => !c.url.endsWith('/read'))).toHaveLength(0);
  });

  it('images in messages show as thumbnails from the image route', async () => {
    const image = (id: string, name: string) => ({ id, name, type: 'image/png', size: 10 });
    list = {
      ...OPEN,
      tickets: [{
        ...OPEN.tickets[0]!,
        images: [image('im_open12345678', 'opening.png')],
        messages: [{ id: 1, from: 'staff', by: 'human', body: 'Is this it?', created_at: at(2), images: [image('im_reply1234567', 'reply.png')] }],
      }],
    };
    show();
    const reply = (await screen.findByRole('img', { name: 'reply.png' })) as HTMLImageElement;
    expect(reply.getAttribute('src')).toBe('/api/v2/support/tickets/t1/images/im_reply1234567');
    expect(screen.getByRole('img', { name: 'opening.png' }).getAttribute('src')).toBe('/api/v2/support/tickets/t1/images/im_open12345678');
    expect(screen.getByText('Is this it?')).toBeTruthy();
  });
});

describe('Tico support › waiting for a reply', () => {
  const NOTE = 'Sent to Tico support. Replies usually take under 10 minutes and show up here and by email.';
  const mine = { id: 2, from: 'person' as const, body: 'Still failing after the new key', created_at: at(3) };
  const waiting = (status = 'open', pending?: 'sending' | 'failed'): SupportList => ({
    ...OPEN,
    unread: 0,
    tickets: [{ ...OPEN.tickets[0]!, status, unread: 0, messages: [...OPEN.tickets[0]!.messages!, { ...mine, ...(pending && { pending }) }] }],
  });
  const every = () => queryClient.getQueryCache().find({ queryKey: ['support', 'refresh'] })?.observers[0]?.options.refetchInterval;

  it('says so under a delivered message, asks every 15 seconds, and steps back when Tico support replies', async () => {
    list = waiting();
    show();
    expect(await screen.findByText(NOTE)).toBeTruthy();
    expect(every()).toBe(15_000);
    const answered = { ...waiting(), tickets: [{ ...waiting().tickets[0]!, messages: [...waiting().tickets[0]!.messages!, { id: 3, from: 'staff' as const, body: 'Fixed now', created_at: at(4) }] }] };
    list = answered;
    act(() => {
      queryClient.setQueryData(ticketsQuery.queryKey, answered);
    });
    await screen.findByText('Fixed now');
    expect(screen.queryByText(NOTE)).toBeNull();
    expect(every()).toBe(60_000);
  });

  it('stays away when Tico support spoke last or the ticket is closed', async () => {
    show();
    await screen.findByText('We see it. Try the new key.');
    expect(screen.queryByText(NOTE)).toBeNull();
    expect(every()).toBe(60_000);
    list = waiting('closed');
    act(() => {
      queryClient.setQueryData(ticketsQuery.queryKey, list);
    });
    await screen.findByText(mine.body);
    expect(screen.queryByText(NOTE)).toBeNull();
    expect(every()).toBe(60_000);
  });

  it('stays away when the person spoke last on a newer ticket that is closed, though an older one is open', async () => {
    const older = { ...OPEN.tickets[0]!, unread: 0 };
    const newer = { ...waiting('closed').tickets[0]!, id: 't2', message: 'A second question', created_at: at(2) };
    list = { ...OPEN, unread: 0, tickets: [newer, older] };
    show();
    await screen.findByText(mine.body);
    expect(screen.queryByText(NOTE)).toBeNull();
    expect(every()).toBe(60_000);
  });

  it('stays away while the message is sending or was not sent', async () => {
    for (const pending of ['sending', 'failed'] as const) {
      calls = [];
      const held = waiting('open', pending);
      // the server has not seen it; the read that lands keeps the local row (queries.ts keepPending)
      queryClient.setQueryData(ticketsQuery.queryKey, held);
      show();
      await screen.findByText(mine.body);
      await waitFor(() => expect(calls.some((c) => c.url === '/api/v2/support/tickets')).toBe(true));
      expect(screen.queryByText(/^Sent to Tico support/)).toBeNull();
      expect(every()).toBe(60_000);
      cleanup();
      queryClient.clear();
    }
  });
});

describe('Tico support starters @s3597', () => {
  it('step away when the person clicks into the box, stay away while words are in it, and come back when they leave it empty', async () => {
    list = { enabled: true, unread: 0, tickets: [] };
    show();
    await screen.findByRole('button', { name: 'An agent is stuck' });
    const box = (await screen.findByRole('textbox', { name: 'Message Tico support' })) as HTMLTextAreaElement;
    // support.css hides the starters while the composer is entered (data-in) or holds words (is-typing)
    const composer = box.closest('.composer') as HTMLElement;
    const away = () => composer.hasAttribute('data-in') || composer.classList.contains('is-typing');
    expect(away()).toBe(false);
    act(() => box.focus());
    expect(away()).toBe(false);
    fireEvent.pointerDown(box);
    expect(away()).toBe(true);
    act(() => box.blur());
    expect(away()).toBe(false);
    fireEvent.change(box, { target: { value: 'Help' } });
    expect(away()).toBe(true);
  });
});

describe('Tico support actions', () => {
  it('Tico may write to support but never send diagnostics or images or delete the history', async () => {
    const ids = actionsCatalog(await loadAllActions()).map((a) => a.id);
    expect(ids).toEqual(expect.arrayContaining(['support.open', 'support.send', 'support.newTicket', 'support.markRead']));
    expect(ids).not.toContain('support.sendDiagnostics');
    expect(ids).not.toContain('support.sendImages');
    expect(ids).not.toContain('support.deleteHistory');
    const r = await run('support.sendDiagnostics', { message: 'Hi', diagnostics: 'd'.repeat(64) }, { via: 'tico' });
    expect(r).toEqual({ ok: false, error: 'not_allowed' });
    expect(posts()).toHaveLength(0);
  });
});

describe('Tico support › Diagnostics @s1125', () => {
  const bundle = { id: 'd1', bytes: 100, text: JSON.stringify({ format: 1, computers: { a: 1 }, logs: ['x'] }, null, 2) };
  const open = () => {
    reply = (url) => (url.startsWith('/api/v2/support/diagnostics') ? { status: 200, body: bundle } : undefined);
    render(
      <QueryClientProvider client={queryClient}>
        <Diagnostics open onOpenChange={() => {}} attached={null} onAttach={() => {}} />
      </QueryClientProvider>,
    );
  };

  it('shows exactly what goes before it is attached, and the next message carries it', async () => {
    reply = (url) => (url.startsWith('/api/v2/support/diagnostics?performance_hours=24') ? { status: 200, body: { id: 'd1', text: '{"version":"0.0.1"}', bytes: 20 } } : undefined);
    show();
    await screen.findByText('We see it. Try the new key.');
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Attach diagnostics' }));
    const dlg = await screen.findByRole('dialog', { name: 'Diagnostics' });
    await waitFor(() => expect((within(dlg).getByRole('textbox', { name: 'Diagnostics' }) as HTMLTextAreaElement).value).toBe('{"version":"0.0.1"}'));
    expect(posts().filter((c) => c.url.includes('/messages') || c.url.includes('/diagnostics'))).toHaveLength(0);
    fireEvent.click(within(dlg).getByRole('button', { name: 'Attach' }));
    await say('Here is what it says');
    await waitFor(() => expect(posts().find((c) => c.url.endsWith('/messages'))?.body).toEqual({ message: 'Here is what it says', diagnostics: 'd1' }));
  });

  it('an edit stays in the text; Refresh captures again', async () => {
    open();
    const text = (await screen.findByRole('textbox', { name: 'Diagnostics' })) as HTMLTextAreaElement;
    await waitFor(() => expect(JSON.parse(text.value)).toHaveProperty('logs'));
    fireEvent.change(text, { target: { value: JSON.stringify({ format: 1, computers: { a: 1 } }) } });
    expect(JSON.parse(text.value)).not.toHaveProperty('logs');
    calls = [];
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(calls.some((c) => c.method === 'GET' && c.url.startsWith('/api/v2/support/diagnostics'))).toBe(true));
    await waitFor(() => expect(JSON.parse(text.value)).toHaveProperty('logs'));
  });

  it('what failed in this browser goes with the capture, with no message or address', async () => {
    vi.mocked(browserFailures).mockImplementation((await vi.importActual<typeof Failures>('./failures')).browserFailures);
    act(() => noteFailure('error', { filename: 'https://app.example.test/assets/main-abc.js', lineno: 12, colno: 4 }));
    open();
    await waitFor(() => expect(posts().at(-1)).toMatchObject({ url: '/api/v2/support/diagnostics/capture', method: 'POST' }));
    const body = posts().at(-1)?.body as { browser: { file: string; line: number; kind: string }[]; performance_hours: number };
    expect(body.performance_hours).toBe(24);
    expect(body.browser[0]).toMatchObject({ kind: 'error', file: 'main-abc.js', line: 12 });
    expect(JSON.stringify(body.browser)).not.toContain('example.test');
  });
});
