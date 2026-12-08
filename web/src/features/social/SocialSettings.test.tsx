import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Toasts } from '@/kit/Toast';
import { accountsQuery, followSignIn, statusQuery } from './queries';
import { SocialSettings } from './SocialSettings';

vi.mock(import('./queries'), async (original) => ({
  ...await original(),
  followSignIn: vi.fn(),
}));

const ACCOUNT = {
  account_id: 'acct-1', platform: 'twitter', username: 'acmelights', display_name: 'Acme Lights',
  profile_url: 'https://social.example.test/acmelights', profile_picture: null, is_active: true,
  needs_reconnection: false, platform_status: 'connected',
};
const STATUS = { configured: true, gateway_connected: true, profile: null, accounts_count: 1 };
const POLICY = {
  settings: { 'social:external': 'ask_first', 'slack:internal': 'on_their_own' },
  effective: { 'social:external': 'ask_first' },
};
const QUEUE = {
  profile_id: 'profile-1', next_slots: [],
  schedule: { name: 'Public posts', timezone: 'Etc/UTC', active: true, slots: [{ dayOfWeek: 1, time: '09:30' }] },
};
const PAGE = (items: object[], pagination: Record<string, unknown> | null = null) => ({ items, pagination, profile_id: 'profile-1' });
const COMMENT_DATE = '2026-09-20T09:00:00Z';
const REVIEW_DATE = '2026-09-21T10:00:00Z';
const MESSAGE_DATE = '2026-09-22T11:00:00Z';
const POST_MEDIA = { type: 'image', url: 'https://public.example.test/media' };

type Call = { path: string; method: string; body: unknown; key: string | null };

function setup(options: { url?: string; who?: 'admin' | 'member'; cached?: boolean; disconnected?: boolean; fixtures?: Record<string, unknown> } = {}) {
  const path = '/api/v2/';
  const calls: Call[] = [];
  let accounts = [ACCOUNT];
  const fixtures = new Map<string, unknown>([
    ['me', { actor: 'human:ana', email: 'ana@example.test', role: options.who ? 'human' : 'owner' }],
    ['access', { you: options.who }],
    ['social/status', options.disconnected ? { ...STATUS, configured: false, gateway_connected: false } : STATUS],
    ['outbound-actions/policy', POLICY],
    ['social/posts', { posts: [
      { post_id: 'post-1', status: 'scheduled', content: 'A new reading lamp', scheduled_for: '2099-01-01T09:00:00Z',
        platforms: [{ account_id: 'acct-1', platform: 'twitter', platform_post_url: 'https://social.example.test/post-1' }] },
    ] }],
    ['outbound-actions', { items: [], next_cursor: null }],
    ['social/queue/slots', QUEUE],
    ['social/comments', PAGE([{ id: 'post-1', accountId: 'acct-1', platform: 'twitter', content: 'The reading lamp is here' }], { cursor: 'next+page', hasMore: true })],
    ['social/comments?cursor=next%2Bpage', PAGE([{ id: 'post-2', accountId: 'acct-1', platform: 'twitter', content: 'Our next collection' }], { cursor: 'next+page', hasMore: false })],
    ['social/comments/post-1', PAGE([{
      id: 'comment-1', author: { name: 'Jo' }, text: 'Is it dimmable?', createdTime: COMMENT_DATE,
      replies: [{ id: 'reply-1', text: 'There is a switch on the cord', author: { name: 'Acme Lights' } }],
    }])],
    ['social/reviews', PAGE([
      { id: 'review-1', accountId: 'acct-1', platform: 'googlebusiness', rating: 5, text: 'Fast delivery', created: REVIEW_DATE,
        reviewUrl: 'http://reviews.example.test/review-1', reply: { id: 'reply-2', text: 'Thanks for the review' } },
      { id: 'review-2', accountId: 'acct-1', platform: 'googlebusiness', text: 'Well packed', reviewUrl: 'javascript:alert(1)' },
    ])],
    ['social/conversations', PAGE([{ id: 'dm-1', accountId: 'acct-1', platform: 'twitter', participantName: 'Jo', lastMessage: 'Can you ship it?' }])],
    ['social/conversations/dm-1/messages', PAGE([{ id: 'message-1', text: 'Can you ship it to Canada?', updatedTime: MESSAGE_DATE }])],
    ['social/mentions', PAGE([{ id: 'mention-1', accountId: 'acct-1', platform: 'twitter', text: 'Love the lamp from Acme' }])],
    ['social/analytics', { posts: [{ postId: 'post-1', platform: 'twitter', content: 'A new reading lamp', metrics: { impressions: 950, likes: 40, comments: 5, shares: 6 } }] }],
    ...Object.entries(options.fixtures ?? {}),
  ]);
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const rawPath = String(url);
    const name = rawPath.slice(path.length).split('?')[0] ?? '';
    const method = init?.method ?? 'GET';
    const data: unknown = typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body;
    calls.push({ path: rawPath, method, body: data, key: new Headers(init?.headers).get('Idempotency-Key') });
    let result: unknown = fixtures.get(rawPath.slice(path.length)) ?? fixtures.get(name) ?? {};
    if (name === 'social/accounts') result = { accounts, profile_id: 'profile-1' };
    if (method === 'DELETE' && name === 'social/accounts/acct-1') {
      accounts = [];
      result = { disconnected: true, account_id: 'acct-1' };
    }
    if (method === 'POST' && name === 'social/connect') result = { auth_url: 'https://social.example.test/sign-in' };
    if (method === 'PUT' && name === 'outbound-actions/policy') {
      const changed = (data as { settings: Record<string, string> }).settings;
      result = { settings: { ...POLICY.settings, ...changed }, effective: changed };
    }
    if (method === 'POST' && name === 'outbound-actions') result = { action: { state: 'waiting_approval' }, created: true };
    if (method === 'POST' && name === 'social/media/presign') result = {
      upload_url: 'https://upload.example.test/media', public_url: 'https://public.example.test/media', expires_in: 120,
    };
    return new Response(JSON.stringify(result), { headers: { 'Content-Type': 'application/json' } });
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  if (options.cached) {
    client.setQueryData(statusQuery.queryKey, STATUS);
    client.setQueryData(accountsQuery.queryKey, { accounts, profile_id: 'profile-1' });
  }
  const route = createRootRoute({ component: SocialSettings });
  const history = createMemoryHistory({ initialEntries: [options.url ?? '/settings/social'] });
  const router = createRouter({ routeTree: route, history });
  render(<QueryClientProvider client={client}><RouterProvider router={router} /><Toasts /></QueryClientProvider>);
  const write = (name: string, method = 'POST') => calls.findLast((call) => call.path === path + name && call.method === method);
  return { calls, router, write };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('Social in Settings', () => {
  it('gives an admin account controls and confirms disconnect', async () => {
    const { write } = setup({ who: 'admin' });
    const accounts = await screen.findByRole('region', { name: 'Connected accounts' });
    expect(await within(accounts).findByRole('link', { name: '@acmelights' })).toHaveProperty('href', ACCOUNT.profile_url);
    fireEvent.click(await within(accounts).findByRole('button', { name: 'Disconnect Acme Lights' }));
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Disconnect' }));
    await within(accounts).findByText('No social accounts connected');
    expect(write('social/accounts/acct-1', 'DELETE')?.key).toBeTruthy();
  });

  it('lets a member read accounts without management buttons', async () => {
    setup({ who: 'member' });
    await screen.findByText('@acmelights');
    expect(screen.queryByRole('button', { name: /disconnect|connect linkedin/i })).toBeNull();
  });

  it('opens platform sign-in using the canonical Social return address', async () => {
    const { write } = setup();
    fireEvent.click(await screen.findByRole('button', { name: 'Connect LinkedIn' }));
    await waitFor(() => expect(followSignIn).toHaveBeenCalledWith('https://social.example.test/sign-in'));
    expect(write('social/connect')).toMatchObject({
      body: { platform: 'linkedin', redirect_url: `${window.location.origin}/settings/social` },
      key: expect.any(String),
    });
  });

  it('refreshes both cached reads after OAuth and removes only its query parameters', async () => {
    const params = new URLSearchParams({
      connected: 'linkedin', error: '', platform: 'linkedin', username: 'acmelights', profileId: 'profile-1',
      accountId: 'acct-1', request_id: 'request-1', stage: 'complete', missing_permissions: '[]',
      accountNotice: 'example', billingNotice: 'example', connect_token: 'example-token', keep: 'yes',
    });
    const { router, calls } = setup({ url: `/settings/social?${params.toString()}#panel`, cached: true });
    expect(await screen.findByText('LinkedIn connected · @acmelights')).toBeTruthy();
    await waitFor(() => {
      expect(calls.filter(({ path }) => path === '/api/v2/social/status')).toHaveLength(1);
      expect(calls.filter(({ path }) => path === '/api/v2/social/accounts')).toHaveLength(1);
      expect(router.history.location.href).toBe('/settings/social?keep=yes#panel');
    });
  });

  it('shows the Gateway setup link while an OAuth refusal is displayed', async () => {
    const { router } = setup({ url: '/settings/social?error=access_denied&platform=linkedin&request_id=request-1&stage=authorize&connect_token=example-token', disconnected: true });
    expect((await screen.findByRole('alert')).textContent).toContain('LinkedIn connection failed');
    expect((await screen.findByRole('link', { name: 'Open Providers' })).getAttribute('href')).toBe('/settings/providers');
    expect(router.history.location.search).toBe('');
  });

  it('saves the social policy with an idempotency key', async () => {
    const { write } = setup();
    const select = await screen.findByRole('combobox', { name: 'Social posting policy' });
    fireEvent.click(select);
    const never = await screen.findByRole('option', { name: 'Never' });
    fireEvent.pointerDown(never, { pointerType: 'mouse' });
    fireEvent.click(never);
    await waitFor(() => expect(write('outbound-actions/policy', 'PUT')).toMatchObject({
      body: { settings: { 'social:external': 'never' } }, key: expect.any(String),
    }));
    await waitFor(() => expect(select.textContent).toContain('Never'));
  });

  it.each(['single', 'thread', 'thread with media', 'scheduled'] as const)('queues a %s post through the outbound gate', async (mode) => {
    const { write } = setup();
    const compose = await screen.findByRole('region', { name: 'Compose post' });
    const form = within(compose);
    fireEvent.click(await form.findByRole('checkbox', { name: /acmelights/i }));
    fireEvent.change(form.getByRole('textbox', { name: 'Post content' }), { target: { value: 'A brighter desk' } });
    const expected: Record<string, unknown> = { content: 'A brighter desk', platforms: [{ platform: 'twitter', account_id: 'acct-1' }] };
    if (mode === 'thread' || mode === 'thread with media') {
      fireEvent.click(form.getByRole('button', { name: 'Add tweet to thread' }));
      fireEvent.change(form.getByRole('textbox', { name: 'Tweet 2' }), { target: { value: 'It comes in two finishes' } });
      fireEvent.click(form.getByRole('button', { name: 'Add tweet to thread' }));
      fireEvent.change(form.getByRole('textbox', { name: 'Tweet 3' }), { target: { value: 'Both ship next week' } });
      if (mode === 'thread with media') {
        fireEvent.change(form.getByRole('textbox', { name: 'Media URL' }), { target: { value: POST_MEDIA.url } });
        fireEvent.click(form.getByRole('button', { name: 'Add URL' }));
        expected.media_items = [POST_MEDIA];
      }
      expected.platform_specific_data = { threadItems: [
        { content: 'A brighter desk', ...(mode === 'thread with media' ? { mediaItems: [POST_MEDIA] } : {}) },
        { content: 'It comes in two finishes' },
        { content: 'Both ship next week' },
      ] };
    }
    if (mode === 'scheduled') {
      fireEvent.click(form.getByRole('button', { name: 'Schedule' }));
      fireEvent.change(form.getByLabelText(/Publish date and time/), { target: { value: '2099-01-02T13:30' } });
      expected.scheduled_for = new Date('2099-01-02T13:30').toISOString();
      expected.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    } else expected.publish_now = true;
    fireEvent.click(compose.querySelector('button[type="submit"]')!);
    expect(await form.findByText('Waiting for approval')).toBeTruthy();
    const call = write('outbound-actions');
    expect(call).toMatchObject({
      body: { channel: 'social', operation: 'post', destination: 'twitter:acct-1', occurrence_key: call?.key, payload: expected },
      key: expect.stringMatching(/^ui-social:/),
    });
  });

  it('uploads media directly and attaches the public URL to the queued post', async () => {
    const { calls, write } = setup();
    const compose = await screen.findByRole('region', { name: 'Compose post' });
    const form = within(compose);
    fireEvent.click(await form.findByRole('checkbox', { name: /acmelights/i }));
    const file = new File(['abc'], 'lamp.png', { type: 'image/png' });
    fireEvent.change(form.getByLabelText('Upload an image or video'), { target: { files: [file] } });
    expect(await form.findByText('lamp.png')).toBeTruthy();
    expect(write('social/media/presign')).toMatchObject({
      body: { filename: 'lamp.png', content_type: 'image/png', size: 3 }, key: expect.any(String),
    });
    expect(calls.find(({ path }) => path === 'https://upload.example.test/media')).toMatchObject({ method: 'PUT', body: file, key: null });
    fireEvent.submit(compose.querySelector('form')!);
    await waitFor(() => expect(write('outbound-actions')).toMatchObject({
      body: { payload: { media_items: [{ type: 'image', url: 'https://public.example.test/media' }] } },
    }));
  });

  it('opens posts, comments, reviews, DMs and analytics and replies through the queue', async () => {
    const { write } = setup();
    const row = await screen.findByText('A new reading lamp');
    expect(row).toBeTruthy();
    expect(screen.getByRole('link', { name: 'X (Twitter)' }).getAttribute('href')).toBe('https://social.example.test/post-1');
    fireEvent.click(screen.getByRole('button', { name: 'Inbox & Reviews' }));
    const posts = await screen.findByText('The reading lamp is here');
    fireEvent.click(screen.getByRole('button', { name: 'View comments' }));
    const comment = await screen.findByText('Is it dimmable?');
    expect(comment.closest('.social-inbox-item')?.querySelector('time')?.dateTime).toBe(COMMENT_DATE);
    expect(screen.getByText('There is a switch on the cord')).toBeTruthy();
    const replies = within(comment.closest('.social-inbox-item') as HTMLElement);
    fireEvent.click(replies.getByRole('button', { name: 'Reply' }));
    fireEvent.change(replies.getByRole('textbox', { name: 'Write a reply' }), { target: { value: 'Yes' } });
    fireEvent.click(replies.getByRole('button', { name: 'Send reply' }));
    await waitFor(() => expect(write('outbound-actions')).toMatchObject({
      body: { operation: 'reply_comment', payload: { account_id: 'acct-1', post_id: 'post-1', comment_id: 'comment-1', message: 'Yes' } },
    }));
    expect(posts).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Reviews' }));
    const review = await screen.findByText('Fast delivery');
    expect(review.closest('.social-inbox-item')?.querySelector('time')?.dateTime).toBe(REVIEW_DATE);
    expect(screen.getByText('Thanks for the review')).toBeTruthy();
    expect(screen.getAllByRole('link', { name: 'Open review' }).map((link) => link.getAttribute('href'))).toEqual(['http://reviews.example.test/review-1']);
    const unsafeReview = screen.getByText('Well packed');
    expect(unsafeReview.closest('.social-inbox-item')?.querySelector('a')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'DMs' }));
    fireEvent.click(await screen.findByRole('button', { name: 'View messages' }));
    const message = await screen.findByText('Can you ship it to Canada?');
    expect(message.closest('.social-inbox-item')?.querySelector('time')?.dateTime).toBe(MESSAGE_DATE);
    fireEvent.click(screen.getByRole('button', { name: 'Mentions' }));
    expect(await screen.findByText('Love the lamp from Acme')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Analytics & Schedule' }));
    const table = await screen.findByRole('table', { name: 'Post analytics' });
    expect(within(table).getByText('950 / —')).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: 'Edit slots' }));
    fireEvent.change(screen.getByLabelText('Time for slot 1'), { target: { value: '10:00' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save slots' }));
    await waitFor(() => expect(write('social/queue/slots', 'PUT')).toMatchObject({
      body: { name: 'Public posts', timezone: 'Etc/UTC', active: true, slots: [{ day_of_week: 1, time: '10:00' }] },
    }));
  });

  it('decodes provider text once when displaying Social snippets', async () => {
    const content = 'Owner Identity &amp; Payment &lt;v1&gt; &quot;OK&quot; &#39;go&#39;';
    const decoded = `Owner Identity & Payment <v1> "OK" 'go'`;
    const nested = '&amp;lt;';
    setup({ fixtures: {
      'social/posts': { posts: [{ post_id: 'post-1', content, platforms: [{ platform: 'twitter', account_id: 'acct-1' }] }] },
      'social/comments': PAGE([{
        id: 'post-1', platform: 'twitter', content,
        replies: [{ id: 'reply-1', text: nested }],
      }]),
      'social/analytics': { posts: [
        { postId: 'post-1', platform: 'twitter', content },
        { postId: 'post-2', platform: 'twitter', text: nested },
      ] },
    } });

    const posts = await screen.findByRole('region', { name: 'Recent and scheduled posts' });
    expect((await within(posts).findByText(decoded)).textContent).toBe(decoded);

    fireEvent.click(screen.getByRole('button', { name: 'Inbox & Reviews' }));
    const inbox = await screen.findByRole('region', { name: 'Inbox and reviews' });
    expect((await within(inbox).findByText(decoded)).textContent).toBe(decoded);
    expect(within(inbox).getByRole('group', { name: 'Existing replies' }).textContent).toContain('&lt;');

    fireEvent.click(screen.getByRole('button', { name: 'Analytics & Schedule' }));
    const table = await screen.findByRole('table', { name: 'Post analytics' });
    expect(within(table).getByRole('cell', { name: decoded }).getAttribute('title')).toBe(decoded);
    expect(within(table).getByRole('cell', { name: '&lt;' }).textContent).toBe('&lt;');
  });

  it('loads another comments page with pagination.cursor and stops at the last page', async () => {
    const { calls } = setup();
    fireEvent.click(await screen.findByRole('button', { name: 'Inbox & Reviews' }));
    await screen.findByText('The reading lamp is here');
    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByText('Our next collection')).toBeTruthy();
    expect(screen.getByText('The reading lamp is here')).toBeTruthy();
    expect(calls.some(({ path }) => path === '/api/v2/social/comments?cursor=next%2Bpage')).toBe(true);
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });
});
