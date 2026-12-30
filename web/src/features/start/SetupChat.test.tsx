import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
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

const SKIPS = 'tico.setup.skipped.here';
const COMPUTER = { id: 'r1', label: 'Server computer', online: true, revoked_at: null };

/** The record as the server holds it: an answer to the tools question is kept on it, so a read after it says so. */
let held: SetupRecord;

function serve(record: SetupRecord, subs: unknown = READY) {
  held = record;
  answers = {
    'GET /api/v2/setup': () => ({ body: held }),
    'PUT /api/v2/setup/tools': (body) => {
      const { named, skip } = body as { named: NonNullable<SetupRecord['tools']>['named']; skip: boolean };
      held = { ...held, tools: { named, answered: skip ? 'skipped' : 'done' } };
      return { body: held };
    },
    'GET /api/v2/model-subscriptions': { body: subs },
    'GET /api/v2/mail/google': { body: NO_GOOGLE },
    'GET /api/v2/google': { body: GOOGLE },
    'POST /api/v2/setup/complete': { body: { ...record, completed: record.completed ?? 'now', live_owed: false, needed: false } },
    'PUT /api/v2/setup': { body: record },
    'GET /api/v2/assistant/info': { body: { available: true, bot: 'assistant', can_turn_on: false, state: 'active', room_id: 'room-1' } },
    'POST /api/v2/assistant/messages': { body: { id: 'm1' } },
    'GET /api/v2/operations': { body: { computers: [COMPUTER] } },
    'GET /api/v2/cloud-machines': { body: { offered: false, shared: null, cluster: null } },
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
  // Most tests are not about the OpenRouter step; those that are clear this.
  localStorage.setItem(SKIPS, JSON.stringify(['openrouter']));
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
    await waitFor(() => expect(within(card()).getAllByRole('button', { name: 'Connect' })).toHaveLength(3));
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
    skipIn(await waitFor(() => cardUnder(/What tools do you use/)));
    // The finish itself hands the setup to Tico (the server says it once Tico runs): nothing is sent from here that a
    // reload could lose
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
    expect(sent('POST', '/api/v2/setup/complete')[0]!.body).toEqual({ hand_off: true });
    expect(sent('POST', '/api/v2/assistant/messages')).toHaveLength(0);
    // no seat starts on a guess: Tico asks what winning looks like, then hires
    expect(sent('PUT', '/api/v2/setup')[0]!.body).toMatchObject({ selected: {} });
    expect(wentLive(renderHook(() => useSetupTranscript()).result.current)).toBe(false);
  });

  it('with no plan to connect, Skip goes live at once and says where a model is connected later', async () => {
    serve(FRESH, NONE);
    answers['POST /api/v2/setup/complete'] = refusal(409, 'busy', 'Setup is busy');
    show();
    skipIn(await waitFor(() => cardUnder(/^Connect your own Claude/)));
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
    expect(sent('POST', '/api/v2/setup/complete')[0]!.body).toEqual({ hand_off: true });
    // a finish that fails is not a dead end either
    answers['POST /api/v2/setup/complete'] = { body: { ...FRESH, completed: 'now', needed: false } };
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(2));
    const later = cardUnder(/once I have a model/);
    const links = within(later).getAllByRole('link').map((a) => a.getAttribute('href'));
    expect(links.filter((href) => href?.startsWith('/'))).toEqual(['/settings/providers', '/settings/computers']);
    expect(log().queryByText(/Connect Gmail/)).toBeNull();
    expect(sent('POST', '/api/v2/model-subscriptions')).toHaveLength(0);
  });

  it.each([
    ['a company key unless the owner says otherwise', true, { owner_id: '' }],
    ['the owner’s own key once unticked', false, {}],
  ])('saves a pasted key as %s', async (_name, company, owner) => {
    serve(FRESH, NONE);
    answers['POST /api/v2/model-subscriptions'] = { body: { id: 's1', name: 'Anthropic key' } };
    show();
    const card = within((await screen.findByText('Gemini')).closest('.setup-card') as HTMLElement);
    expect(card.getByText(/Skip this/)).toBeTruthy();
    fireEvent.click(await card.findByRole('button', { name: 'API key' }));
    // no word of Skip while there is none to press
    expect(card.queryByText(/Skip this/)).toBeNull();
    const box = card.getByRole('checkbox', { name: 'Company key (shared with team and Decide)' });
    expect(box.getAttribute('aria-checked')).toBe('true');
    if (!company) fireEvent.click(box);
    fireEvent.change(card.getByLabelText('Key'), { target: { value: 'sk-ant-made-up' } });
    fireEvent.click(card.getAllByRole('button', { name: 'Connect' }).at(-1)!);
    await waitFor(() => expect(sent('POST', '/api/v2/model-subscriptions')).toHaveLength(1));
    expect(sent('POST', '/api/v2/model-subscriptions')[0]!.body).toEqual({ kind: 'anthropic_key', secret: 'sk-ant-made-up', ...owner });
  });

  it('takes an OpenRouter key as Tico’s own, and goes on once the server says it is connected', async () => {
    let connected = false;
    serve(FRESH, NONE);
    answers['GET /api/v2/providers'] = () => ({ body: { enabled: [], default: {}, revision: 1, openrouter_connected: connected } });
    answers['POST /api/v2/providers/openrouter'] = () => {
      connected = true;
      return { body: { openrouter_connected: true } };
    };
    show();
    const card = within(await waitFor(() => cardUnder(/^Connect your own Claude/)));
    fireEvent.click(card.getByRole('button', { name: 'API key' }));
    fireEvent.click(card.getByRole('combobox', { name: 'Provider' }));
    fireEvent.click(await screen.findByRole('option', { name: 'OpenRouter' }));
    await waitFor(() => expect(card.queryByRole('checkbox', { name: /Company key/ })).toBeNull());
    fireEvent.change(card.getByLabelText('Key'), { target: { value: 'sk-or-made-up' } });
    fireEvent.click(card.getAllByRole('button', { name: 'Connect' }).at(-1)!);
    expect(await log().findByText(/Connect Gmail/)).toBeTruthy();
    expect(card.getByText('OpenRouter')).toBeTruthy();
    expect(sent('POST', '/api/v2/providers/openrouter').map((c) => c.body)).toEqual([{ secret: 'sk-or-made-up' }]);
    expect(sent('POST', '/api/v2/model-subscriptions')).toHaveLength(0);
  });

  const openRouterSaves = () => {
    let connected = false;
    answers['GET /api/v2/providers'] = () => ({ body: { enabled: [], default: {}, revision: 1, openrouter_connected: connected } });
    answers['POST /api/v2/providers/openrouter'] = (body) => {
      connected = (body as { secret: string }).secret.startsWith('sk-or-');
      return connected ? { body: { openrouter_connected: true } } : refusal(422, 'secret', 'It starts with sk-or-');
    };
  };

  it('asks for an OpenRouter key once a subscription is connected, says why one is refused, and goes on with a good one', async () => {
    localStorage.clear();
    serve(FRESH);
    openRouterSaves();
    show();
    const card = within(await waitFor(() => cardUnder(/^Add an OpenRouter key/)));
    expect(log().queryByText(/Connect Gmail/)).toBeNull();
    const key = card.getByLabelText('OpenRouter key') as HTMLInputElement;
    expect(key.type).toBe('password');
    fireEvent.change(key, { target: { value: 'sk-made-up' } });
    fireEvent.click(card.getByRole('button', { name: 'Connect' }));
    expect((await card.findByRole('alert')).textContent).toBe('It starts with sk-or-');
    fireEvent.change(card.getByLabelText('OpenRouter key'), { target: { value: 'sk-or-made-up' } });
    fireEvent.click(card.getByRole('button', { name: 'Connect' }));
    expect(await log().findByText(/Connect Gmail/)).toBeTruthy();
    expect(sent('POST', '/api/v2/providers/openrouter').at(-1)!.body).toEqual({ secret: 'sk-or-made-up' });
  });

  it('asks for it with the subscription skipped too: a key goes on to Gmail, and only skipping both goes live', async () => {
    localStorage.clear();
    serve(FRESH, NONE);
    openRouterSaves();
    const { unmount } = show();
    skipIn(await waitFor(() => cardUnder(/^Connect your own Claude/)));
    skipIn(await waitFor(() => cardUnder(/^Add an OpenRouter key/)));
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
    expect(cardUnder(/once I have a model/)).toBeTruthy();
    unmount();

    localStorage.setItem(SKIPS, JSON.stringify(['plan']));
    calls = [];
    show();
    const card = within(await waitFor(() => cardUnder(/^Add an OpenRouter key/)));
    fireEvent.change(card.getByLabelText('OpenRouter key'), { target: { value: 'sk-or-made-up' } });
    fireEvent.click(card.getByRole('button', { name: 'Connect' }));
    expect(await log().findByText(/Connect Gmail/)).toBeTruthy();
    expect(within(cardUnder(/^Connect your own Claude/)).getByText('Skipped')).toBeTruthy();
    expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(0);
  });

  it('offers Gemini, signed in through Antigravity', async () => {
    serve(FRESH, NONE);
    answers['POST /api/v2/model-subscriptions/connect'] = refusal(409, 'runner_version', 'Update the computer');
    show();
    const row = (await screen.findByText('Gemini')).closest('.setup-row') as HTMLElement;
    fireEvent.click(within(row).getByRole('button', { name: 'Connect' }));
    await waitFor(() => expect(sent('POST', '/api/v2/model-subscriptions/connect')[0]?.body).toMatchObject({ kind: 'antigravity_login' }));
  });

  it('with no computer online, waits for one instead of failing a sign-in, takes a key meanwhile, and opens when it connects', async () => {
    let online = false;
    let saved = false;
    serve(FRESH, NONE);
    answers['GET /api/v2/operations'] = () => ({ body: { computers: online ? [COMPUTER] : [{ ...COMPUTER, online: false }] } });
    answers['GET /api/v2/model-subscriptions'] = () => ({ body: saved ? READY : NONE });
    answers['POST /api/v2/model-subscriptions'] = () => {
      saved = true;
      return { body: { id: 's1', name: 'Anthropic key' } };
    };
    show();
    const card = (await screen.findByText('Gemini')).closest('.setup-card') as HTMLElement;
    const link = await within(card).findByRole('link', { name: 'Add a computer' });
    expect(link.getAttribute('href')).toBe('/settings/computers');
    const connects = () => within(card).getAllByRole<HTMLButtonElement>('button', { name: 'Connect' });
    expect(connects().every((b) => b.disabled)).toBe(true);
    // it came online: the next look opens the sign-ins
    online = true;
    await queryClient.refetchQueries({ queryKey: ['team', 'computers'] });
    await waitFor(() => expect(connects().some((b) => b.disabled)).toBe(false));
    expect(within(card).queryByRole('link', { name: 'Add a computer' })).toBeNull();
    // and gone again, a key still connects
    online = false;
    await queryClient.refetchQueries({ queryKey: ['team', 'computers'] });
    await within(card).findByRole('link', { name: 'Add a computer' });
    fireEvent.click(within(card).getByRole('button', { name: 'API key' }));
    fireEvent.change(within(card).getByLabelText('Key'), { target: { value: 'sk-ant-made-up' } });
    fireEvent.click(connects().at(-1)!);
    await log().findByText(/Connect Gmail/);
    expect(sent('POST', '/api/v2/model-subscriptions/connect')).toHaveLength(0);
  });

  it('on Tico Cloud a sign-in with no computer online still starts, as it starts the company’s machine', async () => {
    serve(FRESH, NONE);
    answers['GET /api/v2/operations'] = { body: { computers: [] } };
    answers['GET /api/v2/cloud-machines'] = { body: { offered: true, shared: null, cluster: null } };
    answers['POST /api/v2/model-subscriptions/connect'] = { body: { id: '', runner_id: '', state: 'requested', waking: true, message: 'Starting your computer' } };
    show();
    const row = (await screen.findByText('Claude')).closest('.setup-row') as HTMLElement;
    await waitFor(() => expect(sent('GET', '/api/v2/cloud-machines')).toHaveLength(1));
    fireEvent.click(within(row).getByRole('button', { name: 'Connect' }));
    expect(await screen.findByText('Starting your computer')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Add a computer' })).toBeNull();
  });

  it.each([
    ['waits for a computer on a self-hosted install', true, { body: { offered: false, shared: null, cluster: null } }, { body: { computers: [] } }],
    ['waits for none on Tico Cloud', false, { body: { offered: true, shared: null, cluster: null } }, { body: { computers: [] } }],
    ['waits for none when Tico Cloud cannot be read', false, refusal(500, 'internal', 'Try again'), { body: { computers: [] } }],
    ['waits for none when the computers cannot be read', false, { body: { offered: false, shared: null, cluster: null } }, refusal(500, 'internal', 'Try again')],
  ])('%s, and closes the sign-ins only while it waits', async (_, waits, cloud, computers) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      serve(FRESH, NONE);
      answers['GET /api/v2/cloud-machines'] = cloud;
      answers['GET /api/v2/operations'] = computers;
      show();
      const card = (await screen.findByText('Gemini')).closest('.setup-card') as HTMLElement;
      await waitFor(() => expect(sent('GET', '/api/v2/operations')).toHaveLength(1));
      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(sent('GET', '/api/v2/cloud-machines')).toHaveLength(1);
      expect(sent('GET', '/api/v2/operations').length > 1).toBe(waits);
      expect(within(card).getAllByRole<HTMLButtonElement>('button', { name: 'Connect' }).map((b) => b.disabled)).toEqual([waits, waits, waits]);
      expect(!!within(card).queryByRole('link', { name: 'Add a computer' })).toBe(waits);
    } finally {
      vi.useRealTimers();
    }
  });

  it('with no Google OAuth app, Skip leads and setting the app up is the quieter choice', async () => {
    serve({ ...FRESH, tools: { named: [], answered: 'skipped' } });
    answers['GET /api/v2/mail/google'] = { body: { ...NO_GOOGLE, configured: false } };
    answers['GET /api/v2/google'] = { body: { ...GOOGLE, oauth: { configured: false, source: '', redirect_uri: '', client_id: null } } };
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    const gmail = await waitFor(() => cardUnder(/Connect Gmail/));
    const setUp = await within(gmail).findByRole('button', { name: 'Google OAuth' });
    const skip = within(gmail).getByRole('button', { name: 'Skip' });
    expect(skip.className).toContain('btn-fill');
    expect(setUp.className).not.toContain('btn-fill');
    expect(within(gmail).queryByRole('button', { name: 'Connect Google' })).toBeNull();
    fireEvent.click(skip);
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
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
    serve({ ...FRESH, tools: { named: [], answered: 'skipped' } });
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

describe('Setup for a company given a brief', () => {
  it('opens on connecting its AI, never asks for tools, and goes live after Gmail', async () => {
    let saved = false;
    serve({ ...FRESH, brief: { given: true, applied: false } }, NONE);
    answers['GET /api/v2/model-subscriptions'] = () => ({ body: saved ? READY : NONE });
    answers['POST /api/v2/model-subscriptions'] = () => {
      saved = true;
      return { body: { id: 's1', name: 'Anthropic key' } };
    };
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    expect(await log().findByText('Your team is ready. Connect your AI so it can start.')).toBeTruthy();
    expect(log().queryByText(/^Hi, I'm Tico\./)).toBeNull();
    const card = () => log().getByText('Gemini').closest('.setup-card') as HTMLElement;
    await waitFor(() => expect(within(card()).getAllByRole('button', { name: 'Connect' })).toHaveLength(3));
    expect(within(card()).getByText('Claude')).toBeTruthy();
    expect(within(card()).getByText('ChatGPT')).toBeTruthy();
    fireEvent.click(within(card()).getByRole('button', { name: 'API key' }));
    fireEvent.change(within(card()).getByLabelText('Key'), { target: { value: 'sk-ant-made-up' } });
    fireEvent.click(within(card()).getAllByRole('button', { name: 'Connect' }).at(-1)!);
    skipIn(await waitFor(() => cardUnder(/Connect Gmail/)));
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
    expect(log().queryByText(/What tools do you use/)).toBeNull();
    expect(sent('PUT', '/api/v2/setup/tools')).toHaveLength(0);
  });
});

describe('What tools do you use?', () => {
  // A plan connected and Gmail skipped: the tools question is the step before going live.
  async function atTools() {
    localStorage.setItem(SKIPS, JSON.stringify(['openrouter', 'email']));
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    return waitFor(() => cardUnder(/^What tools do you use\?$/));
  }
  const row = (card: HTMLElement, name: string) => within(within(card).getByRole('group', { name }));
  const press = (card: HTMLElement, rowName: string, pick: string) => fireEvent.click(row(card, rowName).getByRole('button', { name: pick }));

  it('asks after Gmail, with a row for team chat, tasks, CRM and the rest, an Other field, Done and Skip, and does not go live yet', async () => {
    serve(FRESH);
    const card = await atTools();
    expect(row(card, 'Team chat').getAllByRole('button').map((b) => b.textContent)).toEqual(['Slack', 'Microsoft Teams', 'None']);
    expect(row(card, 'Tasks').getAllByRole('button').map((b) => b.textContent)).toEqual(['Tico', 'Linear', 'Jira', 'Asana']);
    expect(row(card, 'CRM').getAllByRole('button').map((b) => b.textContent)).toEqual(['HubSpot', 'Pipedrive', 'Attio', 'None']);
    expect(row(card, 'Also').getAllByRole('button').map((b) => b.textContent)).toEqual(['Google Calendar', 'Google Drive', 'Notion']);
    expect(within(card).getByLabelText('Other')).toBeTruthy();
    expect(within(card).getByRole('button', { name: 'Done' })).toBeTruthy();
    expect(within(card).getByRole('button', { name: 'Skip' })).toBeTruthy();
    // nothing in it asks for a sign-in or a key
    expect(within(card).queryByRole('button', { name: /Connect|Sign in/ })).toBeNull();
    expect(card.querySelector('input[type=password]')).toBeNull();
    expect(log().queryByText(/desktop app/)).toBeNull();
    expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(0);
  });

  it('Done sends the picks with their rows, shows them as done, then goes live once', async () => {
    serve(FRESH);
    const card = await atTools();
    press(card, 'Team chat', 'Slack');
    press(card, 'Tasks', 'Jira');
    // one per row: Linear takes Jira's place
    press(card, 'Tasks', 'Linear');
    press(card, 'CRM', 'HubSpot');
    expect(row(card, 'Tasks').getByRole('button', { name: 'Linear' }).getAttribute('aria-pressed')).toBe('true');
    expect(row(card, 'Tasks').getByRole('button', { name: 'Jira' }).getAttribute('aria-pressed')).toBe('false');
    fireEvent.click(within(card).getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(sent('PUT', '/api/v2/setup/tools')).toHaveLength(1));
    expect(sent('PUT', '/api/v2/setup/tools')[0]!.body).toEqual({
      named: [
        { id: 'slack', name: 'Slack', row: 'chat' },
        { id: 'linear', name: 'Linear', row: 'tasks' },
        { id: 'hubspot', name: 'HubSpot', row: 'crm' },
      ],
      skip: false,
    });
    const done = await waitFor(() => within(cardUnder(/^What tools do you use\?$/)).getByText('Slack, Linear, HubSpot'));
    expect(done.closest('.setup-card')?.textContent).toContain('Tools');
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
    await new Promise((r) => setTimeout(r, 50));
    expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1);
  });

  it('a name that looks like a key is refused with "Names only, no keys", keeps the card and does not go live', async () => {
    serve(FRESH);
    answers['PUT /api/v2/setup/tools'] = refusal(422, 'looks_like_key', 'That looks like a key');
    const card = await atTools();
    fireEvent.change(within(card).getByLabelText('Other'), { target: { value: 'sk-made-up-0000000000000000' } });
    fireEvent.click(within(card).getByRole('button', { name: 'Done' }));
    expect((await within(card).findByRole('alert')).textContent).toBe('Names only, no keys');
    expect(within(card).getByRole('button', { name: 'Done' })).toBeTruthy();
    expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(0);
    expect(log().queryByText(/desktop app/)).toBeNull();
  });

  it('a key longer than a name is refused as a key, and a long plain name for its length', async () => {
    serve(FRESH);
    const card = await atTools();
    const done = (value: string) => {
      fireEvent.change(within(card).getByLabelText('Other'), { target: { value } });
      fireEvent.click(within(card).getByRole('button', { name: 'Done' }));
    };
    answers['PUT /api/v2/setup/tools'] = refusal(422, 'looks_like_key', 'Names only, no keys');
    done('sk-made-up-' + '0'.repeat(50));
    expect((await within(card).findByRole('alert')).textContent).toBe('Names only, no keys');
    answers['PUT /api/v2/setup/tools'] = refusal(422, 'validation', 'A tool is a name of at most 40 characters');
    done('The tool we use for everything at the bakery');
    await waitFor(() => expect(within(card).getByRole('alert').textContent).toBe('A name is at most 40 characters'));
    answers['PUT /api/v2/setup/tools'] = refusal(422, 'validation', 'At most 12 tools');
    done(Array.from({ length: 13 }, (_, n) => `Tool ${n}`).join(','));
    await waitFor(() => expect(within(card).getByRole('alert').textContent).toBe('At most 12 tools'));
    expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(0);
  });

  it('the whole of a very long entry and of a long list reaches the server, which alone knows a key', async () => {
    serve(FRESH);
    const key = 'sk-made-up-' + '0'.repeat(50);
    // Answers as the server does: a key in any name first, then the limits.
    answers['PUT /api/v2/setup/tools'] = (body) =>
      (body as { named: { name: string }[] }).named.some((n) => n.name.includes(key))
        ? refusal(422, 'looks_like_key', 'Names only, no keys')
        : refusal(422, 'validation', 'At most 12 tools');
    const card = await atTools();
    const done = (value: string) => {
      fireEvent.change(within(card).getByLabelText('Other'), { target: { value } });
      fireEvent.click(within(card).getByRole('button', { name: 'Done' }));
    };
    const many = Array.from({ length: 60 }, (_, n) => `Tool ${n}`).join(',');
    done('our tool '.repeat(1000) + key);
    expect((await within(card).findByRole('alert')).textContent).toBe('Names only, no keys');
    done(many);
    await waitFor(() => expect(within(card).getByRole('alert').textContent).toBe('At most 12 tools'));
    done(`${many},${key}`);
    await waitFor(() => expect(within(card).getByRole('alert').textContent).toBe('Names only, no keys'));
    expect(sent('PUT', '/api/v2/setup/tools')).toHaveLength(3);
    expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(0);
  });

  it('Skip sends nothing named, shows the step skipped and goes on', async () => {
    serve(FRESH);
    const card = await atTools();
    skipIn(card);
    await waitFor(() => expect(sent('PUT', '/api/v2/setup/tools')).toHaveLength(1));
    expect(sent('PUT', '/api/v2/setup/tools')[0]!.body).toEqual({ named: [], skip: true });
    expect(await within(cardUnder(/^What tools do you use\?$/)).findByText('Skipped')).toBeTruthy();
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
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
