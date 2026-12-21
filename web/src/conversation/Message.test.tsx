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
import { connectsGoogle, FOLD_LINES, Message } from './Message';
import { timelineKey } from './queries';
import type { ChatMessage, Variant } from './types';

vi.mock('@/live', async (actual) => ({ ...(await actual<typeof Live>()), useFollow: () => {}, onTopic: () => () => {} }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('@/kit/Toast', async (actual) => ({ ...(await actual<typeof ToastModule>()), toast: vi.fn() }));
// The browser dialog and the Google card are other features' (the app loads them lazily): stand-ins keep this file to
// what a message hands them, and spare it building both feature barrels.
vi.mock('@/features/team/exports', () => ({
  BrowserDialog: ({ tool, account, title }: { tool: string; account: string; title: string }) => <div role="dialog" aria-label={title} data-opens={`${tool}/${account}`} />,
}));
vi.mock('@/features/library/exports', () => ({ InlineGoogleConnect: () => <p>Connect Google card</p> }));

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

describe('Copy on the hover row, on a computer (#6842)', () => {
  const writeText = vi.fn(async (_text: string) => {});
  beforeEach(() => {
    writeText.mockReset();
    writeText.mockImplementation(async () => {});
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  });
  afterEach(() => vi.useRealTimers());
  const rowOf = (text: string | RegExp) => screen.findByText(text).then((el) => el.closest('.msg')!.querySelector<HTMLElement>(':scope > .msg-acts'));
  const names = (row: HTMLElement | null) => (row ? within(row).getAllByRole('button').map((b) => b.getAttribute('aria-label')) : []);
  // the kit's copy icon is drawn with a rect, its check is one stroke
  const drawn = (b: HTMLElement) => (b.querySelector('svg rect') ? 'copy' : 'check');

  it('comes first in the row, before Read and Reply', async () => {
    serve();
    show([msg(1, 'bot:qa', `Report. ${'Beds sold well this week. '.repeat(80)}`)]);
    expect(names(await rowOf(/^Report. Beds sold well/))).toEqual(['Copy message', 'Read', 'Reply']);
  });

  it.each<Variant>(['tico', 'task'])('shows in the %s chat too', async (variant) => {
    serve();
    // in Tico's own chat a reply is Tico's; another agent's lone line there is a report, not a message
    show([msg(1, ME, 'Is the plan ready?'), msg(2, variant === 'tico' ? 'bot:tico' : 'bot:qa', 'The plan is ready')], { variant });
    expect(names(await rowOf('The plan is ready'))[0]).toBe('Copy message');
  });

  it('on your own message it is in the row on its left side, as Reply is', async () => {
    serve();
    show([msg(1, ME, 'Ship it Friday')]);
    const mine = (await screen.findByText('Ship it Friday')).closest('.msg')!;
    expect(mine.className).toContain('is-mine');
    expect(names(mine.querySelector<HTMLElement>(':scope > .msg-acts'))).toEqual(['Copy message', 'Reply']);
  });

  it('copies the words as written, the same text the phone takes, and shows a check for 1.5 seconds with no pop-up', async () => {
    serve();
    show([msg(1, 'bot:qa', 'Send it **today**\n\n# Plan')]);
    const button = within((await rowOf('today'))!).getByRole('button', { name: 'Copy message' });
    expect(drawn(button)).toBe('copy');
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    await act(async () => {
      fireEvent.click(button);
    });
    expect(writeText).toHaveBeenCalledWith('Send it **today**\n\n# Plan');
    expect(drawn(button)).toBe('check');
    expect(toast).not.toHaveBeenCalled();
    act(() => {
      vi.advanceTimersByTime(1499);
    });
    expect(drawn(button)).toBe('check');
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(drawn(button)).toBe('copy');
  });

  it('a second copy shows its own full 1.5 seconds, and a refusal after a copy puts Copy back at once', async () => {
    serve();
    show([msg(1, 'bot:qa', 'The plan is ready')]);
    const button = within((await rowOf('The plan is ready'))!).getByRole('button', { name: 'Copy message' });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    await act(async () => {
      fireEvent.click(button);
    });
    act(() => {
      vi.advanceTimersByTime(1400);
    });
    await act(async () => {
      fireEvent.click(button);
    });
    act(() => {
      vi.advanceTimersByTime(1499);
    });
    expect(drawn(button)).toBe('check');
    writeText.mockImplementation(async () => {
      throw new Error('denied');
    });
    await act(async () => {
      fireEvent.click(button);
    });
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ text: "Couldn't copy", kind: 'failed' }));
    expect(drawn(button)).toBe('copy');
  });

  it('a screen reader hears "Copied"', async () => {
    serve();
    show([msg(1, 'bot:qa', 'The plan is ready')]);
    const row = (await rowOf('The plan is ready'))!;
    fireEvent.click(within(row).getByRole('button', { name: 'Copy message' }));
    await waitFor(() => expect(within(row).getByRole('status').textContent).toBe('Copied'));
  });

  it('when the browser refuses the clipboard, "Couldn\'t copy" shows and the icon stays Copy', async () => {
    writeText.mockImplementation(async () => {
      throw new Error('denied');
    });
    serve();
    show([msg(1, 'bot:qa', 'The plan is ready')]);
    const button = within((await rowOf('The plan is ready'))!).getByRole('button', { name: 'Copy message' });
    fireEvent.click(button);
    await waitFor(() => expect(toast).toHaveBeenCalledWith(expect.objectContaining({ text: "Couldn't copy", kind: 'failed' })));
    expect(drawn(button)).toBe('copy');
  });

  it('a message with no words, a deleted one, or one still sending offers no Copy', async () => {
    serve();
    const shot = { id: 'f2', name: 'shot.png', content_type: 'image/png' };
    show([
      { ...msg(1, 'bot:qa', ''), refs: { attachments: [shot] } } as ChatMessage,
      msg(2, ANA, 'Gone', { deleted: true }),
      msg(3, ME, 'On its way', { pending: 'sending' }),
      msg(4, 'bot:qa', 'Still here'),
    ]);
    await screen.findByText('Still here');
    expect(screen.getAllByRole('button', { name: 'Copy message' })).toHaveLength(1);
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

  it('draws the sender’s face in its line with initials, in the colour it has everywhere', async () => {
    serve();
    const actors = [{ id: BOT, kind: 'agent', name: 'Finance Owner', hue: 250 }];
    queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.map((a) => [a.id, a])) });
    show([msg(1, BOT, 'Cash is healthy')]);
    await screen.findByText('Cash is healthy');
    const face = document.querySelector<HTMLElement>('.msg-meta .av');
    // a 16 has no letters (a blank tile): the line's face is a 22 set small, with them
    expect(face?.textContent).toBe('FO');
    expect(face?.classList.contains('is-agent')).toBe(true);
    expect(face?.style.getPropertyValue('--h')).toBe('250');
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

  it('hides automatic bot turn reply quotes for inline messages, but keeps quotes for explicit Reply threads', async () => {
    serve();
    show([
      msg(1, ME, 'how are the new ways of posting working?'),
      msg(2, ME, 'just ask me what you want and I can approve at once'),
      msg(3, 'bot:qa', 'The new posting setup works.', {
        in_reply_to: 'm1',
        reply_to: { id: 'm1', author: ME, excerpt: 'how are the new ways of posting working?' },
        refs: { turn_id: 'r1' },
      }),
      msg(4, ME, 'Specifically the Tuesday post', {
        in_reply_to: 'm3',
        reply_to: { id: 'm3', author: 'bot:qa', excerpt: 'The new posting setup works.' },
      }),
      msg(5, ME, 'And one more unrelated thought'),
      msg(6, 'bot:qa', 'Tuesday post goes out at 11:00.', {
        in_reply_to: 'm4',
        reply_to: { id: 'm4', author: ME, excerpt: 'Specifically the Tuesday post' },
        refs: { turn_id: 'r2' },
      }),
    ]);
    await screen.findByText('Tuesday post goes out at 11:00.');
    // m3 is an automatic bot turn reply to inline m1 (across inline m2): no unwanted reply quote
    expect(screen.queryByRole('button', { name: /how are the new ways of posting working\?/ })).toBeNull();
    // m4 was an explicit human Reply: its quote is kept, and m6's reply to that Reply thread across m5 keeps its quote
    expect(screen.getByRole('button', { name: /The new posting setup works\./ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Specifically the Tuesday post/ })).toBeTruthy();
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
  it('has Open browser, which opens that account\'s browser in place', async () => {
    serve();
    const asked = { ...msg(1, 'bot:finance', 'Sign in to Stripe for the Wells import.\n\nOpen the browser below, finish there, then reply Done.'), refs: { shows: ['browser:stripe/acct-9'], asks: ME } };
    show([asked as ChatMessage]);
    fireEvent.click(await screen.findByRole('button', { name: 'Open browser' }));
    const dialog = await screen.findByRole('dialog', { name: 'Sign in to Stripe for the Wells import.' });
    expect(dialog.getAttribute('data-opens')).toBe('stripe/acct-9');
  });

  it('shows nothing when it asks no one, or someone else', async () => {
    serve();
    const said = (n: number, asks?: string) => ({ ...msg(n, 'bot:finance', `Sign in ${n}`), refs: { shows: ['browser:stripe/acct-9'], ...(asks && { asks }) } }) as ChatMessage;
    show([said(1), said(2, ANA)]);
    await screen.findByText('Sign in 2');
    expect(screen.queryByRole('button', { name: 'Open browser' })).toBeNull();
  });
});

describe('A message that shows the Connect Google card', () => {
  const card = (n: number, sender: string, more: Partial<ChatMessage> = {}) =>
    ({ ...msg(n, sender, `Connect it here ${n}`), refs: { shows: ['connect:google'] }, ...more }) as ChatMessage;

  it('shows its reader the live card in a plain reply, no question needed', async () => {
    serve();
    show([card(1, 'bot:tools-owner')]);
    expect(await screen.findByText('Connect Google card')).toBeTruthy();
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

describe('A close card from a comment (backend/comment_cards.py)', () => {
  it('names the turn-down "Keep open" when the card says so, and "Not now" otherwise', async () => {
    const action = (id: string, decline?: string) => ({
      status: 200,
      body: { action: { id, summary: 'Close all', description: 'Close "Launch" and its open sub-task?', status: 'pending', decline } },
    });
    serve((url, method) => {
      if (method !== 'GET') return undefined;
      if (url.endsWith('/api/v2/assistant/actions/close-1')) return action('close-1', 'Keep open');
      if (url.endsWith('/api/v2/assistant/actions/other-1')) return action('other-1');
      return undefined;
    });
    show([
      { ...msg(1, 'bot:botops', 'For Ana: close it?'), refs: { assistant: true, action: 'close-1' } },
      { ...msg(2, 'bot:botops', 'For Ana: delete it?'), refs: { assistant: true, action: 'other-1' } },
    ]);
    expect(await screen.findByRole('button', { name: 'Keep open' })).toBeTruthy();
    expect(screen.getAllByRole('button', { name: 'Close all' })).toHaveLength(2);
    expect(screen.getAllByRole('button', { name: 'Not now' })).toHaveLength(1);
  });

  it('lists what only its owner reads (the sub-tasks it closes too) on the card itself', async () => {
    serve((url, method) => {
      if (method !== 'GET' || !url.endsWith('/api/v2/assistant/actions/close-2')) return undefined;
      return {
        status: 200,
        body: { action: { id: 'close-2', summary: 'Close all', description: 'Close "Launch"?', status: 'pending', listed: ['Closes too: Check the copy'] } },
      };
    });
    show([{ ...msg(1, 'bot:botops', 'For Ana: close it?'), refs: { assistant: true, action: 'close-2' } }]);
    expect(await screen.findByText('Closes too: Check the copy')).toBeTruthy();
  });
});

describe('An Inbox Rules Confirm card', () => {
  const card = (body: Record<string, unknown>, description: string) => (url: string, method: string) =>
    url.endsWith('/api/v2/assistant/actions/act-2') && method === 'GET'
      ? { status: 200, body: { action: { id: 'act-2', summary: 'Save these Inbox Rules', description, status: 'pending', method: 'PUT', path: '/api/v2/inbox/rules', body } } }
      : undefined;
  const needs = () => show([{ ...msg(1, 'bot:tico', 'Needs your OK: Save these Inbox Rules'), refs: { assistant: true, action: 'act-2' } }]);

  it('shows every line of the rules it saves before the tap', async () => {
    serve(card({ rules: 'Prioritize:\nCustomers.\n\nHide:\nEverything.' }, 'Replace your Inbox Rules with these'));
    needs();
    const ask = await screen.findByRole('region', { name: 'Tico asks first' });
    for (const line of ['Prioritize:', 'Customers.', 'Hide:', 'Everything.']) expect(within(ask).getByText(line)).toBeTruthy();
    expect(within(ask).getByRole('button', { name: 'Save these Inbox Rules' })).toBeTruthy();
  });

  it('says it clears them when the text is empty', async () => {
    serve(card({ rules: '' }, 'Clear all your Inbox Rules'));
    needs();
    const ask = await screen.findByRole('region', { name: 'Tico asks first' });
    expect(within(ask).getByText('No rules')).toBeTruthy();
    expect(within(ask).getByText('Clear all your Inbox Rules')).toBeTruthy();
  });
});

describe('A new API token from a card (backend/route_policy.py person_tap)', () => {
  it('shows the token once, after the tap, and never keeps it in the card or the query cache', async () => {
    const TOKEN = 'tico_pat_synthetic_value_for_test_only';
    let status = 'pending';
    serve((url, method) => {
      if (url.endsWith('/api/v2/assistant/actions/tok-1') && method === 'GET')
        return { status: 200, body: { action: { id: 'tok-1', summary: 'Make it', description: 'Make a new API token “Zapier”', status } } };
      if (url.endsWith('/api/v2/assistant/actions/tok-1/confirm') && method === 'POST') {
        status = 'done';
        return {
          status: 200,
          body: {
            action: { id: 'tok-1', summary: 'Make it', description: 'Make a new API token “Zapier”', status },
            shown_once: { token: TOKEN, id: 'k1', label: 'Zapier', expires_at: '2027-01-10T00:00:00Z' },
          },
        };
      }
      return undefined;
    });
    show([{ ...msg(1, 'bot:tico', 'Needs your OK: Make it'), refs: { assistant: true, action: 'tok-1' } }]);
    fireEvent.click(await screen.findByRole('button', { name: 'Make it' }));
    expect(await screen.findByText(TOKEN)).toBeTruthy();
    expect(screen.getByText(/shown once/)).toBeTruthy();
    expect(JSON.stringify(queryClient.getQueryCache().getAll().map((q) => q.state.data))).not.toContain(TOKEN);
  });
});

describe('Withdraw @ on a message of yours', () => {
  const rowOf = async (text: RegExp) => (await screen.findByText(text)).closest<HTMLElement>('.msg')!;

  it('takes back its @s: the message stays, marked Withdrawn, and offers it no more', async () => {
    const asked = msg(1, ME, 'Can you check the copy @ana?');
    serve((url, method) => (method === 'POST' && url.includes('/withdraw') ? { status: 200, body: { ...asked, withdrawn_at: at(2) } } : undefined));
    show([asked]);
    fireEvent.click(within(await rowOf(/Can you check the copy/)).getByRole('button', { name: 'Withdraw @' }));
    expect(await within(await rowOf(/Can you check the copy/)).findByText('Withdrawn')).toBeTruthy();
    expect(calls.some((c) => c.method === 'POST' && c.url.endsWith('/api/v2/messages/m1/withdraw'))).toBe(true);
    expect(within(await rowOf(/Can you check the copy/)).queryByRole('button', { name: 'Withdraw @' })).toBeNull();
  });

  it('is offered only on your own message that @s someone', async () => {
    serve();
    show([msg(1, ME, 'Ship it Friday'), msg(2, ANA, 'Ready @me?')]);
    expect(within(await rowOf(/Ship it Friday/)).queryByRole('button', { name: 'Withdraw @' })).toBeNull();
    expect(within(await rowOf(/Ready/)).queryByRole('button', { name: 'Withdraw @' })).toBeNull();
  });

  it("shows someone else's withdrawn message quietly, words and all", async () => {
    serve();
    show([msg(1, ANA, 'Is the deploy done @me?', { withdrawn_at: at(3) })]);
    expect(await within(await rowOf(/Is the deploy done/)).findByText('Withdrawn')).toBeTruthy();
  });
});

describe('Message fold height', () => {
  const LONG_BODY = Array.from({ length: 30 }, (_, i) => `Line ${i + 1} of a long message`).join('\n');
  const savedScrollHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollHeight');
  const savedRO = globalThis.ResizeObserver;
  let measuredHeight = 0;
  let roCallback: ResizeObserverCallback | null = null;

  beforeEach(() => {
    measuredHeight = 0;
    roCallback = null;
    Object.defineProperty(HTMLElement.prototype, 'scrollHeight', {
      configurable: true,
      get() {
        return this.classList?.contains('msg-body') ? measuredHeight : 0;
      },
    });
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(cb: ResizeObserverCallback) {
          roCallback = cb;
        }
        observe() {}
        disconnect() {}
      },
    );
  });

  afterEach(() => {
    if (savedScrollHeight) Object.defineProperty(HTMLElement.prototype, 'scrollHeight', savedScrollHeight);
    else delete (HTMLElement.prototype as { scrollHeight?: unknown }).scrollHeight;
    if (savedRO) globalThis.ResizeObserver = savedRO;
  });

  const renderMessage = (wrapperClass: string, style?: Record<string, string>) => {
    queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
    return render(
      <QueryClientProvider client={queryClient}>
        <article className={wrapperClass} style={{ lineHeight: '20px', ...style }}>
          <Message m={msg(1, 'bot:qa', LONG_BODY)} variant="side" me={ME} />
        </article>
      </QueryClientProvider>,
    );
  };

  it('folds at 40 lines by default and falls back safely when --msg-fold-lines is invalid', () => {
    measuredHeight = (FOLD_LINES + 5) * 20;
    const { container, unmount } = renderMessage('ibx-card');
    expect(container.querySelector('.msg-body.is-folded')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Read all ›' })).toBeTruthy();
    unmount();

    const bad = renderMessage('ibx-card', { '--msg-fold-lines': 'auto' });
    expect(bad.container.querySelector('.msg-body.is-folded')).toBeTruthy();
  });

  it('uses 120 lines inside .ibx-mob-card (3x default), preserves remeasure and Read all expand', async () => {
    const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
    const here = import.meta.url; // not inline: Vite rewrites `new URL(..., import.meta.url)` to an asset URL
    const css = fs.readFileSync(new URL('./conversation.css', here), 'utf8');
    const rule = /\.ibx-mob-card\s*\{[^}]*--msg-fold-lines\s*:\s*120[^}]*\}/.exec(css)?.[0];
    expect(rule).toBeTruthy();
    expect(css).toContain('.msg-body.is-folded{max-height:calc(var(--msg-fold-lines,40) * 1lh);');

    const styleEl = document.createElement('style');
    styleEl.textContent = rule!;
    document.head.appendChild(styleEl);
    try {
      // 80 lines (2x normal limit) stays unfolded inside simplified mobile Inbox
      measuredHeight = 80 * 20;
      const { container } = renderMessage('ibx-card ibx-mob-card');
      expect(container.querySelector('.msg-body.is-folded')).toBeNull();
      expect(screen.queryByRole('button', { name: 'Read all ›' })).toBeNull();

      // Exactly 120 lines stays unfolded; growing past 120 lines folds on remeasure
      measuredHeight = 120 * 20;
      act(() => roCallback?.([], {} as ResizeObserver));
      expect(container.querySelector('.msg-body.is-folded')).toBeNull();

      measuredHeight = 121 * 20;
      act(() => roCallback?.([], {} as ResizeObserver));
      expect(container.querySelector('.msg-body.is-folded')).toBeTruthy();
      const readAll = screen.getByRole('button', { name: 'Read all ›' });
      fireEvent.click(readAll);
      expect(await screen.findByRole('dialog', { name: 'Qa' })).toBeTruthy();

      // Shrinking back below 120 lines unfolds again
      measuredHeight = 90 * 20;
      act(() => roCallback?.([], {} as ResizeObserver));
      expect(container.querySelector('.msg-body.is-folded')).toBeNull();
    } finally {
      styleEl.remove();
    }
  });
});
