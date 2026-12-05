import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { configQuery, queryClient } from '@/data';
// Keep the lazy Connect plan and Google imports' transforms out of the timed parts.
import '@/features/library/exports';
import '@/features/settings/exports';
import { useSetupOwed } from './gate';
import type { SetupRecord } from './queries';
import { SetupChat } from './SetupChat';
import { keepTranscript, useSetupTranscript, wentLive } from './transcript';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

/* Made-up data only. The server is a table of answers by "METHOD /path" (a function answers from what was sent); anything
   else answers 404. Every call is kept to check what was, and was not, sent. */

type Answer = { status?: number; body: unknown };
let answers: Record<string, Answer | ((body: unknown) => Answer)>;
let calls: { method: string; path: string; body?: unknown }[];

const json = (a: Answer) => new Response(JSON.stringify(a.body), { status: a.status ?? 200, headers: { 'Content-Type': 'application/json' } });
const refusal = (status: number, code: string, detail: string): Answer => ({ status, body: { error: { code, detail } } });
const sent = (method: string, path: string) => calls.filter((c) => c.method === method && c.path === path);

const NAMES = { company_name: 'Acme', app_name: 'Tico', assistant_name: 'Tico', owner_name: '', team_domain: '', website: '' };
const FRESH: SetupRecord = { names: NAMES, answers: {}, selected: {}, completed: null, needed: true };
const READY = { kinds: [], subscriptions: [{ id: 's1', name: 'Claude plan', runtime: 'claude', status: 'working', available: true }] };
const NONE = { kinds: [], subscriptions: [] };
const NO_GOOGLE = { configured: true, mailbox: '', status: 'none', message: null };
const GOOGLE = { can_admin: true, workspace: null, pending: null, me: null, permissions: {}, oauth: { configured: true, source: 'env', redirect_uri: '', client_id: null } };

function serve(record: SetupRecord, subs: unknown = READY) {
  answers = {
    'GET /api/v2/setup': { body: record },
    'GET /api/v2/model-subscriptions': { body: subs },
    'GET /api/v2/mail/google': { body: NO_GOOGLE },
    'GET /api/v2/google': { body: GOOGLE },
    'POST /api/v2/setup/complete': { body: { ...record, completed: record.completed ?? 'now', live_owed: false, needed: false } },
    'PUT /api/v2/setup': { body: record },
    'GET /api/v2/assistant/info': { body: { available: true, bot: 'assistant', can_turn_on: false, state: 'active', room_id: 'room-1' } },
    'POST /api/v2/assistant/messages': { body: { id: 'm1' } },
  };
}

function show() {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        <SetupChat />
      </>
    ),
  });
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', component: () => null });
  const router = createRouter({ routeTree: root.addChildren([tasks]), history: createMemoryHistory({ initialEntries: ['/'] }) });
  const shown = render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return Object.assign(router, { unmount: shown.unmount });
}

const log = () => within(screen.getByRole('log', { name: 'Setup with Tico' }));

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  queryClient.clear();
  keepTranscript([]);
  localStorage.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'owner', slug: null });
  queryClient.setQueryData(configQuery.queryKey, { company_name: 'Acme', onboarding_needed: true } as never);
  calls = [];
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as unknown) : undefined;
    const path = url.split('?')[0]!;
    calls.push({ method, path, body });
    const a = answers[`${method} ${path}`];
    if (!a) return json({ status: 404, body: { error: { code: 'not_found', detail: 'no such thing' } } });
    return json(typeof a === 'function' ? a(body) : a);
  });
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** A step's line whose words match, with the cards under it. */
const cardUnder = (re: RegExp) => log().getByText(re).closest('.msg') as HTMLElement;
const skipIn = (card: HTMLElement) => fireEvent.click(within(card).getByRole('button', { name: 'Skip' }));

describe('Setup in Tico’s chat, for a company started here', () => {
  it('meets Tico, connects nothing until a plan is tested, falls back to a key after a failed sign-in, then hands the setup to Tico', async () => {
    let saved = false;
    serve(FRESH, NONE);
    answers['GET /api/v2/model-subscriptions'] = () => ({ body: saved ? READY : NONE });
    answers['POST /api/v2/model-subscriptions/connect'] = refusal(409, 'offline', 'No computer can sign in');
    answers['POST /api/v2/model-subscriptions'] = (body) => {
      saved = (body as { secret?: string }).secret === 'sk-ant-made-up';
      return saved ? { body: { id: 's1', name: 'Anthropic key' } } : refusal(422, 'secret', 'An Anthropic API key starts with sk-ant-');
    };
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    expect(await log().findByText(/^Hi, I'm Tico\./)).toBeTruthy();
    const card = () => log().getByText('Claude').closest('.setup-card') as HTMLElement;
    await waitFor(() => expect(within(card()).getAllByRole('button', { name: 'Connect' })).toHaveLength(2));
    // Claude's sign-in cannot start: said in the card, and nothing goes on
    fireEvent.click(within(card()).getAllByRole('button', { name: 'Connect' })[0]!);
    expect(await within(card()).findByText('No computer can sign in')).toBeTruthy();
    expect(log().queryByText(/Connect Gmail/)).toBeNull();
    // a wrong key is refused in the server's words; the right one connects
    fireEvent.click(within(card()).getByRole('button', { name: 'API key' }));
    const key = within(card()).getByLabelText('Key') as HTMLInputElement;
    expect(key.type).toBe('password');
    fireEvent.change(key, { target: { value: 'not-a-key' } });
    fireEvent.click(within(card()).getAllByRole('button', { name: 'Connect' }).at(-1)!);
    expect((await within(card()).findByRole('alert')).textContent).toBe('An Anthropic API key starts with sk-ant-');
    fireEvent.change(within(card()).getByLabelText('Key'), { target: { value: 'sk-ant-made-up' } });
    fireEvent.click(within(card()).getAllByRole('button', { name: 'Connect' }).at(-1)!);
    await log().findByText(/Connect Gmail/);
    expect(JSON.stringify(queryClient.getQueryCache().getAll().map((q) => q.state.data))).not.toContain('sk-ant-made-up');

    skipIn(cardUnder(/Connect Gmail/));
    // The finish itself hands the setup to Tico (the server says it once Tico runs): nothing is sent from here that a
    // reload could lose
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
    expect(sent('POST', '/api/v2/setup/complete')[0]!.body).toEqual({ hand_off: true });
    expect(sent('POST', '/api/v2/assistant/messages')).toHaveLength(0);
    // no seat starts on a guess: Tico asks what winning looks like, then hires
    expect(sent('PUT', '/api/v2/setup')[0]!.body).toMatchObject({ selected: {} });
    expect(wentLive(renderHook(() => useSetupTranscript()).result.current)).toBe(false);
  });

  it('a Google sign-in that came back refused says why on the Gmail card', async () => {
    serve(FRESH);
    answers['GET /api/v2/mail/google'] = { body: { ...NO_GOOGLE, status: 'failed', message: 'redirect_uri_mismatch' } };
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    const gmail = await waitFor(() => cardUnder(/Connect Gmail/));
    expect(await within(gmail).findByText('redirect_uri_mismatch')).toBeTruthy();
    expect(within(gmail).getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('a finish that fails says so, keeps the chat, and goes again on Try again', async () => {
    serve(FRESH);
    answers['GET /api/v2/mail/google'] = { body: { ...NO_GOOGLE, status: 'connected', mailbox: 'me@acme.example' } };
    answers['POST /api/v2/setup/complete'] = refusal(409, 'busy', 'Setup is busy');
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(renderHook(() => useSetupTranscript()).result.current).toEqual([]);
    answers['POST /api/v2/setup/complete'] = { body: { ...FRESH, completed: 'now', needed: false } };
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(2));
    expect(await screen.findByRole('log', { name: 'Setup with Tico' })).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('Who sees setup', () => {
  it('only the owner of a company that owes it', () => {
    const owed = () => renderHook(() => useSetupOwed(), { wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider> }).result.current;
    expect(owed()).toBe(true);
    queryClient.setQueryData(['me'], { id: 'human:pat', email: '', role: 'person', slug: null });
    expect(owed()).toBe(false);
    queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'owner', slug: null });
    queryClient.setQueryData(configQuery.queryKey, { company_name: 'Acme', onboarding_needed: false } as never);
    expect(owed()).toBe(false);
  });
});
