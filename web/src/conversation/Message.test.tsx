import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { run } from '@/actions';
import { bind } from '@/actions/bind';
import { keys, queryClient } from '@/data';
import { toast } from '@/kit/Toast';
import type * as Live from '@/live';
import type * as ToastModule from '@/kit/Toast';
import { Conversation } from './Conversation';
import { connectsGoogle, LiveRow, mayFold } from './Message';
import { timelineKey } from './queries';
import type { ChatMessage, Variant } from './types';

vi.mock('@/live', async (actual) => ({ ...(await actual<typeof Live>()), useFollow: () => {}, onTopic: () => () => {} }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('@/kit/Toast', async (actual) => ({ ...(await actual<typeof ToastModule>()), toast: vi.fn() }));

const T = 't1';
const ME = 'human:me';
const ANA = 'human:ana';
const saved = Object.getOwnPropertyDescriptor(Element.prototype, 'clientHeight');
const savedScroll = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTo');
beforeAll(() => {
  Object.defineProperty(Element.prototype, 'clientHeight', { configurable: true, get: () => 600 });
  // jsdom draws no layout: sending scrolls the chat to its end.
  Object.defineProperty(Element.prototype, 'scrollTo', { configurable: true, writable: true, value: () => {} });
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
afterAll(() => {
  if (saved) Object.defineProperty(Element.prototype, 'clientHeight', saved);
  if (savedScroll) Object.defineProperty(Element.prototype, 'scrollTo', savedScroll);
  else delete (Element.prototype as { scrollTo?: unknown }).scrollTo;
});
afterEach(() => {
  vi.unstubAllGlobals();
  delete document.documentElement.dataset.layout;
});

const at = (min: number) => new Date(new Date().setHours(12, min, 0, 0)).toISOString();
const msg = (seq: number, sender: string, body: string, more: Partial<ChatMessage> = {}): ChatMessage => ({
  id: `m${seq}`,
  seq,
  thread_id: T,
  conversation_id: T,
  sender_id: sender,
  body,
  created_at: at(seq),
  ...more,
});

type Reply = { status: number; body: unknown };
const calls: { url: string; method: string; body: unknown }[] = [];
function serve(reply: (url: string, method: string) => Reply | Promise<Reply> | undefined = () => undefined) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    calls.push({ url: String(url), method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined });
    const r = (await reply(String(url), method)) ?? { status: 200, body: { items: [], counts: [] } };
    // a file's bytes, read by range as a card reads them (data/range.ts)
    if (typeof r.body === 'string' && new Headers(init?.headers).has('range'))
      return new Response(r.body, { status: 206, headers: { 'Content-Range': `bytes 0-${r.body.length - 1}/${r.body.length}` } });
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(messages: ChatMessage[], { role = 'person', variant = 'page' }: { role?: 'person' | 'owner'; variant?: Variant } = {}) {
  queryClient.setQueryData(['me'], { id: ME, email: '', role, slug: null });
  if (!queryClient.getQueryData(keys.directory()))
    queryClient.setQueryData(keys.directory(), {
      actors: [{ id: ANA, kind: 'person', name: 'Ana Lima' }],
      byId: { [ANA]: { id: ANA, kind: 'person', name: 'Ana Lima' } },
    });
  queryClient.setQueryData(timelineKey(T), { pages: [{ messages, next_cursor: null, read_marks: {} }], pageParams: [null] });
  const root = createRootRoute({ component: () => <Conversation id={T} variant={variant} /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/threads/t1'] }) });
  bind({ router });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  queryClient.clear();
  calls.length = 0;
  vi.mocked(toast).mockClear();
});

describe('A picture in a message @s197', () => {
  it('opens full size over the page, not in a new tab', async () => {
    serve();
    show([msg(1, 'bot:qa', 'Here it is: ![Chart](/api/v2/files/f1)')]);
    fireEvent.click(await screen.findByRole('img', { name: 'Chart' }));
    const dialog = await screen.findByRole('dialog', { name: 'Chart' });
    expect(dialog.querySelector('img')?.getAttribute('src')).toBe('/api/v2/files/f1');
  });
});

describe('A picture attached to a chat message @s218', () => {
  it('shows as a picture in the message, and opens full size from it, with Download', async () => {
    serve();
    const shot = { id: 'f2', name: 'shot.png', content_type: 'image/png' };
    show([{ ...msg(1, 'bot:qa', 'The new header'), refs: { attachments: [shot] } } as ChatMessage]);
    const pic = await screen.findByRole('button', { name: 'shot.png' });
    expect(pic.querySelector('img')?.getAttribute('src')).toBe('/api/v2/files/f2');
    fireEvent.click(pic);
    const dialog = await screen.findByRole('dialog', { name: 'shot.png' });
    expect(dialog.querySelector('img')?.getAttribute('src')).toBe('/api/v2/files/f2');
    expect(within(dialog).getByRole('link', { name: 'Download' }).getAttribute('href')).toBe('/api/v2/files/f2');
  });

  it('draws a photo from its thumbnail and opens the photo itself', async () => {
    serve();
    const photo = { id: 'f4', name: 'site.jpg', content_type: 'image/jpeg' };
    show([{ ...msg(1, 'bot:qa', 'The site'), refs: { attachments: [photo] } } as ChatMessage]);
    const pic = await screen.findByRole('button', { name: 'site.jpg' });
    expect(pic.querySelector('img')?.getAttribute('src')).toBe('/api/v2/files/f4/thumb');
    fireEvent.click(pic);
    const dialog = await screen.findByRole('dialog', { name: 'site.jpg' });
    expect(dialog.querySelector('img')?.getAttribute('src')).toBe('/api/v2/files/f4');
  });
});

describe('Message actions, on a phone @s181', () => {
  const writeText = vi.fn(async (_text: string) => {});
  beforeEach(() => {
    writeText.mockClear();
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  });

  it('a long press on what an agent said opens Copy as a sheet', async () => {
    document.documentElement.dataset.layout = 'cards';
    serve();
    show([msg(2, 'bot:qa', 'The plan is ready')]);
    const said = await screen.findByText('The plan is ready');
    act(() => {
      fireEvent.contextMenu(said);
    });
    const sheet = await screen.findByRole('menu');
    expect(sheet.className).toContain('is-sheet');
    expect(screen.getByRole('menuitem', { name: 'Copy' })).toBeTruthy();
  });

  it('Copy takes the words as written', async () => {
    document.documentElement.dataset.layout = 'cards';
    serve();
    show([msg(1, ME, 'Send it **today**')]);
    const mine = (await screen.findByText('today')).closest('.msg')!;
    act(() => {
      fireEvent.contextMenu(mine);
    });
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Copy' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('Send it **today**'));
  });

  it('on a computer a right click is left to the browser', async () => {
    serve();
    show([msg(2, 'bot:qa', 'The plan is ready')]);
    expect(fireEvent.contextMenu(await screen.findByText('The plan is ready'))).toBe(true);
    expect(screen.queryByRole('menu')).toBeNull();
  });

  it('Reply from the long press puts the quote above the box', async () => {
    document.documentElement.dataset.layout = 'cards';
    serve();
    show([msg(2, 'bot:qa', 'The plan is ready')]);
    const said = await screen.findByText('The plan is ready');
    act(() => {
      fireEvent.contextMenu(said);
    });
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Reply' }));
    expect((await screen.findByRole('group', { name: 'Replying to' })).textContent).toContain('The plan is ready');
  });
});

describe('A message that came from a Slack thread @s190', () => {
  const fromSlack = (): ChatMessage => ({
    ...msg(3, 'human:ana', 'Can we ship Friday?'),
    refs: {
      slack: { channel: 'C1', channel_name: 'launch', ts: '1789800000.000200', thread_ts: '1789800000.000100', permalink: 'https://example.slack.com/archives/C1/p1' },
      routing: { recipients: [{ bot: 'helper', confidence: 0.9 }] },
    },
  });

  it('the owner reads the whole Slack thread over the page, each message in full', async () => {
    const long = 'Line one of a long note.\nLine two, still there.';
    serve((url) =>
      url.includes('/slack-thread')
        ? {
            status: 200,
            body: {
              messages: [
                { event_id: 'e1', ts: '1789800000.000100', author: 'Sam Rivera', text: long, deleted: false, url: 'https://example.slack.com/archives/C1/p1' },
                { event_id: 'e2', ts: '1789800000.000200', author: 'Ana Lima', text: 'Can we ship Friday?', deleted: false, url: 'https://example.slack.com/archives/C1/p2' },
              ],
            },
          }
        : undefined,
    );
    show([fromSlack()], { role: 'owner' });
    fireEvent.click(await screen.findByRole('button', { name: 'Slack #launch' }));
    const dialog = await screen.findByRole('dialog', { name: 'Slack thread' });
    await waitFor(() => expect(dialog.textContent).toContain('Sam Rivera'));
    expect(dialog.textContent).toContain(long);
    expect(calls.some((c) => c.url.includes('/api/v2/messaging/bots/helper/slack-thread?channel=C1&thread_ts=1789800000.000100'))).toBe(true);
    expect(screen.getByRole('link', { name: 'Open in Slack' }).getAttribute('href')).toBe('https://example.slack.com/archives/C1/p1');
  });

  it('a Slack thread that did not load says why', async () => {
    serve((url) => (url.includes('/slack-thread') ? { status: 403, body: { error: { code: 'forbidden', detail: 'No.' } } } : undefined));
    show([fromSlack()], { role: 'owner' });
    fireEvent.click(await screen.findByRole('button', { name: 'Slack #launch' }));
    const dialog = await screen.findByRole('dialog', { name: 'Slack thread' });
    expect(await within(dialog).findByRole('heading', { name: "The Slack thread didn't load · no access" })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('a Slack thread on screen whose refresh is refused hides its lines and says why', async () => {
    let refuse = false;
    serve((url) =>
      url.includes('/slack-thread')
        ? refuse
          ? { status: 403, body: { error: { code: 'forbidden', detail: 'No.' } } }
          : { status: 200, body: { messages: [{ event_id: 'e1', ts: '1789800000.000100', author: 'Sam Rivera', text: 'Ship it', deleted: false, url: 'https://example.slack.com/archives/C1/p1' }] } }
        : undefined,
    );
    show([fromSlack()], { role: 'owner' });
    fireEvent.click(await screen.findByRole('button', { name: 'Slack #launch' }));
    const dialog = await screen.findByRole('dialog', { name: 'Slack thread' });
    await waitFor(() => expect(dialog.textContent).toContain('Sam Rivera'));
    refuse = true;
    await act(() => queryClient.refetchQueries({ queryKey: ['slackThread'] }));
    expect(await within(dialog).findByRole('heading', { name: "The Slack thread didn't load · no access" })).toBeTruthy();
    expect(dialog.textContent).not.toContain('Sam Rivera');
  });

  it('anyone else gets the link to the message in Slack', async () => {
    serve();
    show([fromSlack()]);
    const link = await screen.findByRole('link', { name: 'Slack #launch' });
    expect(link.getAttribute('href')).toBe('https://example.slack.com/archives/C1/p1');
    expect(screen.queryByRole('button', { name: 'Slack #launch' })).toBeNull();
  });

  it('a message carried from a linked Slack channel (its channel and time there, no link, no agent) still says so', async () => {
    serve();
    show([{ ...msg(4, 'human:ana', 'Shipping Friday'), refs: { slack: { channel: 'C1', ts: '1789800000.000300' } } }], { role: 'owner' });
    expect(await screen.findByText('Slack')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Slack' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Slack' })).toBeNull();
  });
});

describe('Who said it, when the message names no one', () => {
  const BOT = 'bot:01a1d25e-6716-71f9-8c8a-06486add5ed1';

  it('an agent the directory knows is named by it, never by its id', async () => {
    serve();
    const actors = [{ id: BOT, kind: 'agent', name: 'Legal Owner' }];
    queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
    show([msg(1, BOT, 'The letter is queued')]);
    expect(await screen.findByText('Legal Owner')).toBeTruthy();
    expect(screen.queryByText(/01a1d25e/)).toBeNull();
  });

  it('one it does not know reads "Agent"', async () => {
    serve();
    show([msg(1, BOT, 'The letter is queued')]);
    expect(await screen.findByText('Agent')).toBeTruthy();
    expect(screen.queryByText(/01a1d25e/)).toBeNull();
  });
});

describe("Who said it: a small face in the name's line, in every chat", () => {
  it("draws the face before the name, with no column of faces beside the words, a run's later messages too", async () => {
    serve();
    show([msg(1, ANA, 'Shipping Friday'), msg(2, ANA, 'And the notes')]);
    const first = (await screen.findByText('Shipping Friday')).closest('.msg') as HTMLElement;
    const face = first.querySelector('.msg-meta')!.firstElementChild!;
    expect(face.classList.contains('av-16')).toBe(true);
    // beside the name already: a screen reader hears the name once
    expect(face.getAttribute('aria-hidden')).toBe('true');
    expect(face.nextElementSibling?.textContent).toBe('Ana Lima');
    expect(first.querySelector(':scope > :is(.av, .av-dot, .av-gap)')).toBeNull();
    const next = screen.getByText('And the notes').closest('.msg') as HTMLElement;
    expect(next.classList.contains('is-cont')).toBe(true);
    expect(next.querySelector('.av, .av-dot, .av-gap')).toBeNull();
  });

  it('draws a reply being written the same way: its working face in the line with its name', () => {
    queryClient.setQueryData(keys.directory(), { actors: [{ id: 'bot:qa', kind: 'agent', name: 'QA' }], byId: { 'bot:qa': { id: 'bot:qa', kind: 'agent', name: 'QA' } } });
    const { container } = render(
      <QueryClientProvider client={queryClient}>
        <LiveRow r={{ run: 'r1', bot: 'bot:qa', parts: [], typing: null, doing: 'work', ended: false }} variant="side" text="" />
      </QueryClientProvider>,
    );
    const row = container.querySelector('.msg.is-live') as HTMLElement;
    expect(row.querySelector(':scope > .msg-main > .msg-meta > .av-16.is-live + b')?.textContent).toBe('QA');
    expect(row.querySelector(':scope > .av')).toBeNull();
  });
});

describe('Your own messages', () => {
  it('say "You" and the time, and who wrote one for you; a run of yours names you once', async () => {
    serve();
    show([
      msg(1, ANA, 'Shipping Friday'),
      msg(2, ME, 'Great'),
      msg(3, ME, 'Thanks'),
      msg(4, ME, 'Filed the bug', { refs: { via: 'assistant' } }),
      msg(5, ME, 'Weekly report', { refs: { via: 'automation:a1' } }),
      msg(6, ME, 'Daily report', { refs: { via: 'automation:a2' } }),
    ]);
    const mine = await screen.findByText('Great');
    const first = mine.closest('.msg')!;
    expect(within(first as HTMLElement).getByText('You')).toBeTruthy();
    expect(first.querySelector('time')?.getAttribute('dateTime')).toBe(at(2));
    expect(within(screen.getByText('Thanks').closest('.msg') as HTMLElement).queryByText('You')).toBeNull();
    const done = screen.getByText('Filed the bug').closest('.msg') as HTMLElement;
    expect(within(done).getByText('You')).toBeTruthy();
    expect(within(done).getByText('via Assistant')).toBeTruthy();
    // two automations are two writers: each names itself
    expect(within(screen.getByText('Daily report').closest('.msg') as HTMLElement).getByText('via automation')).toBeTruthy();
    expect(screen.getAllByText(/^via /)).toHaveLength(3);
  });
});

describe('Reply with quote @s157', () => {
  it('Tico may reply for the person', async () => {
    serve((url, method) =>
      method === 'POST' && url.endsWith(`/threads/${T}/messages`) ? { status: 200, body: msg(3, ME, 'On it', { in_reply_to: 'm2' }) } : undefined,
    );
    show([msg(2, ANA, 'Shipping Friday')]);
    await screen.findByText('Shipping Friday');
    expect((await run('conversation.reply', { chat: T, message: 'm2', text: 'On it' }, { via: 'tico' })).ok).toBe(true);
    const post = calls.find((c) => c.method === 'POST' && c.url.endsWith(`/threads/${T}/messages`));
    expect(post?.body).toMatchObject({ text: 'On it', in_reply_to: 'm2' });
  });

  it('Reply puts the message above the box, sends in_reply_to, and shows the quote above the reply', async () => {
    serve((url, method) =>
      method === 'POST' && url.endsWith(`/threads/${T}/messages`)
        ? { status: 200, body: msg(3, ME, 'Yes, Friday', { in_reply_to: 'm2', reply_to: { id: 'm2', author: ANA, author_name: 'Ana Lima', excerpt: 'Can we ship Friday?' } }) }
        : undefined,
    );
    show([msg(2, ANA, 'Can we **ship** Friday?')]);
    fireEvent.click(await screen.findByRole('button', { name: 'Reply' }));
    const above = screen.getByRole('group', { name: 'Replying to' });
    expect(above.textContent).toContain('Ana Lima');
    expect(above.textContent).toContain('Can we ship Friday?');
    const box = screen.getByRole('textbox', { name: /^Message/ });
    fireEvent.change(box, { target: { value: 'Yes, Friday' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(calls.find((c) => c.method === 'POST')?.body).toMatchObject({ text: 'Yes, Friday', in_reply_to: 'm2' }));
    expect(screen.queryByRole('group', { name: 'Replying to' })).toBeNull();
    const mine = (await screen.findByText('Yes, Friday')).closest('.msg')!;
    expect(within(mine as HTMLElement).getByRole('button', { name: /Ana Lima/ }).textContent).toContain('Can we ship Friday?');
  });

  it('the quote above the box can be dropped', async () => {
    serve();
    show([msg(2, ANA, 'Can we ship Friday?')]);
    fireEvent.click(await screen.findByRole('button', { name: 'Reply' }));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel reply' }));
    expect(screen.queryByRole('group', { name: 'Replying to' })).toBeNull();
  });

  it('pressing a quote goes to the original when it is loaded; a bot reply right after its target hides the redundant quote', async () => {
    serve();
    show([
      msg(1, ANA, 'Can we ship Friday?'),
      msg(2, 'bot:qa', 'Checking now', { in_reply_to: 'm1' }),
      msg(3, 'bot:ops', 'Yes, looks good', { in_reply_to: 'm1' }),
      msg(4, 'bot:qa', 'And the beds', { reply_to: { id: 'm0', author: ANA, author_name: 'Ana Lima', excerpt: 'An older one' } }),
    ]);
    // m2 answered m1 immediately after it (no redundant quote); m3 answered m1 across m2 (quote shown)
    expect(await screen.findAllByRole('button', { name: /Can we ship Friday\?/ })).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: /Can we ship Friday\?/ }));
    expect(toast).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /An older one/ }));
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ text: 'That message is not loaded' }));
  });

  it("Tico's own chat offers no Reply and hides automatic reply quotes", async () => {
    serve();
    show(
      [
        msg(1, ME, 'How fast are your responses?'),
        msg(2, 'bot:tico', 'Done', { in_reply_to: 'm1', reply_to: { id: 'm1', author: ME, excerpt: 'How fast are your responses?' } }),
      ],
      { variant: 'tico' },
    );
    await screen.findByText('Done');
    expect(screen.queryByRole('button', { name: 'Reply' })).toBeNull();
    expect(screen.queryByRole('button', { name: /How fast are your responses\?/ })).toBeNull();
  });
});

describe('What a message holds besides words (thread-content.html)', () => {
  it('draws a bare web address as a chip naming the thing, opening in a new tab', async () => {
    serve();
    show([msg(1, 'bot:qa', 'Merged https://github.com/fernhill/shop/pull/412 today')]);
    const chip = await screen.findByRole('link', { name: 'shop #412' });
    expect(chip.className).toContain('lchip');
    expect(chip.getAttribute('href')).toBe('https://github.com/fernhill/shop/pull/412');
    expect(chip.getAttribute('target')).toBe('_blank');
  });

  it('keeps words someone chose as a link, and opens an app link beside this thread', async () => {
    serve();
    show([msg(1, 'bot:qa', 'Read [the brief](https://fernhill.example/brief) and [Fix the cart](#/task/t7)')]);
    expect((await screen.findByRole('link', { name: 'the brief' })).className).toBe('lnk');
    const task = screen.getByRole('link', { name: 'Fix the cart' });
    expect(task.className).toContain('lchip');
    expect(task.getAttribute('href')).toBe('/task/t7?chat=thread%3At1&via=thread');
  });

  it('names a page ref by its title, and shows the page small and live under the words', async () => {
    serve((url) => {
      if (url.endsWith('/info')) return { status: 200, body: { file: { id: 'file-0123456789abcdef', title: 'Spring catalog', name: 'catalog.html', mime: 'text/html', library_kind: 'page', size: 10 } } };
      if (url.includes('/versions/2')) return { status: 200, body: '<h1>Spring catalog</h1>' };
      return undefined;
    });
    show([msg(1, 'bot:qa', 'Spec: page:file-0123456789abcdef@2')]);
    const chip = await screen.findByRole('link', { name: 'Spring catalog' });
    expect(chip.getAttribute('href')).toBe('/api/v2/files/file-0123456789abcdef/versions/2');
    const card = await screen.findByRole('button', { name: 'Spring catalog' });
    const frame = await waitFor(() => {
      const f = card.closest('.pcard')?.querySelector('iframe');
      expect(f).toBeTruthy();
      return f!;
    });
    expect(frame.getAttribute('sandbox')).toBe('');
  });

  it('shows a page the reply links the way the Assistant writes it (#/file/<id>) as a page card, not a bare link', async () => {
    serve((url) => {
      if (url.endsWith('/info')) return { status: 200, body: { file: { id: 'file-0123456789abcdef', title: 'Weekly review', name: 'weekly.html', mime: 'text/html', library_kind: 'page', size: 10 } } };
      if (url.includes('/files/file-0123456789abcdef')) return { status: 200, body: '<h1>Weekly review</h1>' };
      return undefined;
    });
    show([msg(1, 'bot:assistant', 'Made it: [Weekly review](#/file/file-0123456789abcdef)')]);
    const card = await screen.findByRole('button', { name: 'Weekly review' });
    expect(card.closest('.pcard')).toBeTruthy();
  });

  it('shows a Word or Excel file by the preview the server made, large on Expand, and its plain chip when there is none', async () => {
    const DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';
    const XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
    let asked = 0;
    serve((url) => {
      if (url === '/api/v2/files/x2/preview')
        return (asked += 1) === 1 ? { status: 202, body: {} } : { status: 200, body: '<html><body class="sheet" data-sheet="Later" data-sheets="2"><table></table></body></html>' };
      if (url === '/api/v2/files/d1/preview') return { status: 200, body: '<!doctype html><html><head></head><body><h1>Quarterly plan</h1><script>alert(1)</script></body></html>' };
      if (url === '/api/v2/files/x1/preview') return { status: 200, body: '<html><body class="sheet" data-sheet="Budget" data-sheets="3"><table><tr><td>Rent</td></tr></table></body></html>' };
      if (url === '/api/v2/files/d2/preview') return { status: 404, body: { code: 'not_found' } };
      return undefined;
    });
    const files = [
      { id: 'd1', name: 'plan.docx', content_type: DOCX },
      { id: 'x1', name: 'budget.xlsx', content_type: XLSX },
      { id: 'd2', name: 'old.docx', content_type: DOCX },
      { id: 'x2', name: 'sent.xlsx', content_type: 'application/octet-stream' }, // known by its name, as the server knows it
    ];
    show([msg(1, 'bot:qa', 'The numbers', { refs: { attachments: files } })]);
    const word = await screen.findByRole('button', { name: 'plan.docx' });
    const frame = await waitFor(() => {
      const f = word.closest('.pcard')?.querySelector('iframe');
      expect(f).toBeTruthy();
      return f!;
    });
    expect(frame.getAttribute('sandbox')).toBe(''); // closed: no scripts, no app origin
    expect(frame.getAttribute('srcdoc')).toContain('<h1>Quarterly plan</h1>');
    expect(frame.getAttribute('srcdoc')).not.toContain('<script'); // lib/safeFrame drew it
    const sheet = await screen.findByRole('button', { name: 'budget.xlsx' });
    await waitFor(() => expect(within(sheet.closest('.pcard') as HTMLElement).getByText('Budget of 3')).toBeTruthy());
    // no preview: the plain chip it always had, which opens the file
    expect((await screen.findByRole('link', { name: /old\.docx/ })).getAttribute('href')).toBe('/api/v2/files/d2');
    // still being made (202): its chip until the preview arrives, then the card; a 404 is never asked again
    expect((await screen.findByRole('link', { name: /sent\.xlsx/ })).getAttribute('href')).toBe('/api/v2/files/x2');
    const later = await screen.findByRole('button', { name: 'sent.xlsx' }, { timeout: 6_000 });
    expect(within(later.closest('.pcard') as HTMLElement).getByText('Later of 2')).toBeTruthy();
    expect(asked).toBe(2);
    expect(calls.filter((c) => c.url === '/api/v2/files/d2/preview')).toHaveLength(1);
    fireEvent.click(word);
    const dialog = await screen.findByRole('dialog', { name: 'plan.docx' });
    expect(dialog.querySelector('iframe')?.getAttribute('srcdoc')).toContain('Quarterly plan');
    expect(within(dialog).getByRole('link', { name: 'Download' }).getAttribute('href')).toBe('/api/v2/files/d1');
  }, 10_000);

  it('shows a picture that does not load as its name', async () => {
    serve();
    show([msg(1, 'bot:qa', 'Shot', { refs: { attachments: [{ id: 'f3', name: 'gone.png', content_type: 'image/png' }] } })]);
    const img = (await screen.findByRole('button', { name: 'gone.png' })).querySelector('img')!;
    fireEvent.error(img);
    expect((await screen.findByRole('link', { name: 'gone.png' })).getAttribute('href')).toBe('/api/v2/files/f3');
  });

  it('a long message offers Read, which shows it full screen', async () => {
    serve();
    show([msg(1, 'bot:qa', `Report. ${'Beds sold well this week. '.repeat(80)}`)]);
    fireEvent.click(await screen.findByRole('button', { name: 'Read' }));
    const dialog = await screen.findByRole('dialog', { name: 'Qa' });
    expect(dialog.textContent).toContain('Beds sold well');
  });

  it('a table expands full screen; code copies', async () => {
    const writeText = vi.fn(async (_t: string) => {});
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    serve();
    show([msg(1, 'bot:qa', '| Bed | Sold |\n| --- | --- |\n| Cedar | 40 |\n\n```\nmake ship\n```')]);
    fireEvent.click(await screen.findByRole('button', { name: 'Copy' }));
    expect(writeText).toHaveBeenCalledWith('make ship');
    fireEvent.click(screen.getAllByRole('button', { name: 'Expand' })[0]!); // the table's; the code block has its own
    const dialog = await screen.findByRole('dialog', { name: 'Table' });
    expect(within(dialog).getByText('Cedar')).toBeTruthy();
  });
});

describe('A question that shows a live browser', () => {
  // The browser opens in a dialog the message loads when first asked (lazy): loaded here once, so the test times only
  // the click, never the first build of that module on a busy machine.
  beforeAll(() => import('@/features/team/exports'), 60_000);

  it('has Open browser, which opens that account\'s browser in place', async () => {
    serve((url) => (url.includes('/browser') ? { status: 200, body: { ok: true } } : undefined));
    const asked = { ...msg(1, 'bot:finance', 'Sign in to Stripe for the Wells import.\n\nOpen the browser below, finish there, then reply Done.'), refs: { shows: ['browser:stripe/acct-9'], asks: ME } };
    show([asked as ChatMessage]);
    fireEvent.click(await screen.findByRole('button', { name: 'Open browser' }));
    expect(await screen.findByRole('dialog', { name: 'Sign in to Stripe for the Wells import.' })).toBeTruthy();
    await waitFor(() => expect(calls.some((c) => c.method === 'POST' && c.url.includes('stripe') && c.url.includes('acct-9'))).toBe(true));
  });

  it('shows nothing when it asks no one, or someone else', async () => {
    serve();
    const said = (n: number, asks?: string) => ({ ...msg(n, 'bot:finance', `Sign in ${n}`), refs: { shows: ['browser:stripe/acct-9'], ...(asks && { asks }) } }) as ChatMessage;
    show([said(1), said(2, ANA)]);
    await screen.findByText('Sign in 2');
    expect(screen.queryByRole('button', { name: 'Open browser' })).toBeNull();
  });

  it('shows nothing for a message that shows no browser', async () => {
    serve();
    show([{ ...msg(1, 'bot:qa', 'See the page'), refs: { shows: ['page:f1@2'] } } as ChatMessage]);
    await screen.findByText('See the page');
    expect(screen.queryByRole('button', { name: 'Open browser' })).toBeNull();
  });
});

describe('A message that shows the Connect Google card', () => {
  // The card is the library feature's, loaded when first shown (lazy): loaded here once, as the browser's dialog is.
  beforeAll(() => import('@/features/library/exports'), 60_000);
  const google = { can_admin: false, workspace: null, pending: null, me: null, permissions: { organize_mail: false, send_mail: false, change_calendar: false } };
  const mine = (status: string) => ({ configured: true, mailbox: 'me@example.test', status, message: null });
  const card = (n: number, sender: string, more: Partial<ChatMessage> = {}) =>
    ({ ...msg(n, sender, `Connect it here ${n}`), refs: { shows: ['connect:google'] }, ...more }) as ChatMessage;

  it('shows its reader the live card in a plain reply, no question needed, and runs their sign-in from it', async () => {
    serve((url, method) =>
      url.endsWith('/api/v2/google') ? { status: 200, body: google } : url.endsWith('/mail/google/connect') && method === 'POST' ? { status: 200, body: { auth_url: 'https://accounts.example.test/auth' } } : url.endsWith('/mail/google') ? { status: 200, body: mine('none') } : undefined,
    );
    show([card(1, 'bot:tools-owner')]);
    fireEvent.click(await screen.findByRole('button', { name: 'Connect Google' }));
    await waitFor(() => expect(calls.some((c) => c.method === 'POST' && c.url.endsWith('/api/v2/mail/google/connect'))).toBe(true));
  });

  it('says connected once their Google is, from the live state, never a stale button', async () => {
    serve((url) => (url.endsWith('/api/v2/google') ? { status: 200, body: google } : url.endsWith('/mail/google') ? { status: 200, body: mine('connected') } : undefined));
    show([card(1, 'bot:tools-owner')]);
    expect(await screen.findByText('Email & Calendar connected')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Connect Google' })).toBeNull();
  });

  it('shows nothing to its sender, once deleted, to someone who is not a person, or for a message that shows no card', () => {
    expect(connectsGoogle(card(1, 'bot:tools-owner'), ME)).toBe(true);
    expect(connectsGoogle(card(1, 'bot:tools-owner', { refs: { shows: ['connect:google'], question: { id: 'q1', to: ANA } } }), ME)).toBe(true);
    expect(connectsGoogle(card(1, ME), ME)).toBe(false);
    expect(connectsGoogle(card(1, 'bot:tools-owner', { deleted: true }), ME)).toBe(false);
    expect(connectsGoogle(card(1, 'bot:tools-owner'), 'bot:qa')).toBe(false);
    expect(connectsGoogle(card(1, 'bot:tools-owner'), undefined)).toBe(false);
    expect(connectsGoogle({ ...msg(1, 'bot:qa', 'See the page'), refs: { shows: ['page:f1@2'] } }, ME)).toBe(false);
  });
});

describe('mayFold', () => {
  it('skips measuring only words that cannot reach forty lines in the narrowest column', () => {
    expect(mayFold('')).toBe(false);
    expect(mayFold('Ship it\n\nThen tell me')).toBe(false);
    expect(mayFold('a'.repeat(300))).toBe(false);
    expect(mayFold(Array.from({ length: 12 }, (_, i) => `${i}`).join('\n'))).toBe(false);
    // one long paragraph wraps: 600 characters is 25 lines of the narrowest column
    expect(mayFold('a'.repeat(600))).toBe(true);
    expect(mayFold(Array.from({ length: 24 }, (_, i) => `${i}`).join('\n'))).toBe(true);
    // taller than their text: a picture, a table, a code block
    expect(mayFold('![chart](/api/files/f1)')).toBe(true);
    expect(mayFold('| a | b |\n| - | - |')).toBe(true);
    expect(mayFold('```\nx\n```')).toBe(true);
  });
});

describe('Interrupted Confirm card recovery (`outcome_unknown`)', () => {
  it('shows Check again, Already applied, and Not applied controls and calls POST /reconcile', async () => {
    let status: 'outcome_unknown' | 'done' | 'failed' = 'outcome_unknown';
    serve((url, method) => {
      const body = calls[calls.length - 1]?.body;
      if (url.endsWith('/api/v2/assistant/actions/act-1') && method === 'GET') {
        return {
          status: 200,
          body: {
            action: {
              id: 'act-1',
              summary: 'Update providers',
              description: 'Update AI providers',
              status,
              result: {
                status_code: 0,
                error: 'The outcome could not be confirmed after an interruption.',
                outcome_unknown: true,
              },
            },
          },
        };
      }
      if (url.endsWith('/api/v2/assistant/actions/act-1/reconcile') && method === 'POST') {
        const res = (body as { resolution?: string })?.resolution;
        if (res === 'acknowledge_done') status = 'done';
        if (res === 'acknowledge_failed') status = 'failed';
        return {
          status: 200,
          body: {
            action: {
              id: 'act-1',
              summary: 'Update providers',
              description: 'Update AI providers',
              status,
              result: null,
            },
          },
        };
      }
      return undefined;
    });
    show([{ ...msg(1, 'bot:tico', 'Needs your OK: Update providers'), refs: { assistant: true, action: 'act-1' } }]);
    expect(await screen.findByText(/Outcome unknown: Update AI providers/)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Check again' }));
    await waitFor(() =>
      expect(
        calls.find((c) => c.method === 'POST' && c.url.endsWith('/api/v2/assistant/actions/act-1/reconcile') && (c.body as { resolution?: string })?.resolution === 'check'),
      ).toBeTruthy(),
    );

    fireEvent.click(screen.getByRole('button', { name: 'Already applied' }));
    await waitFor(() =>
      expect(
        calls.find((c) => c.method === 'POST' && c.url.endsWith('/api/v2/assistant/actions/act-1/reconcile') && (c.body as { resolution?: string })?.resolution === 'acknowledge_done'),
      ).toBeTruthy(),
    );
    expect(await screen.findByText('Done')).toBeTruthy();
  });
});
