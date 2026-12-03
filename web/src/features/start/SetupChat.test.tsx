import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { configQuery, queryClient } from '@/data';
// Keep the lazy Connect plan, Google and tool imports' transforms out of the timed parts.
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
const FRESH: SetupRecord = {
  names: NAMES,
  answers: {},
  selected: {},
  completed: null,
  needed: true,
  company_import: null,
  default_chart: [
    { team: 'Growth', on: true },
    { team: 'Product', on: false },
  ],
};
const PEOPLE = [
  { id: 'priya', name: 'Priya Shah', email: 'priya@acme.example' },
  { id: 'leo', name: 'Leo Park', email: 'leo@acme.example' },
  // typed no email on the setup page: never offered
  { id: 'sam', name: 'Sam Lee' },
];
// A format 0.5 file: Gmail is the email step's, the rest one card each.
const TOOLS = [
  { id: 'gmail', name: 'Gmail' },
  { id: 'shopify', name: 'Shopify' },
  { id: 'linear', name: 'Linear' },
  { id: 'hubspot', name: 'HubSpot' },
];
const FROM_FILE: SetupRecord = {
  ...FRESH,
  completed: '2026-11-23T10:00:00Z',
  live_owed: true,
  company_import: { fingerprint: 'f1', drafts: { waiting: 183, approved: 4 }, people: PEOPLE, tools: TOOLS },
};
const READY = { kinds: [], subscriptions: [{ id: 's1', name: 'Claude plan', runtime: 'claude', status: 'working', available: true }] };
const NONE = { kinds: [], subscriptions: [] };
const CATALOG = {
  services: [
    { id: 'hubspot', name: 'HubSpot', auth_scheme: 'bearer', site: 'app.hubspot.com', mcp_url: '' },
    { id: 'linear', name: 'Linear', auth_scheme: 'header:Authorization', site: 'linear.app', mcp_url: 'https://mcp.linear.app/mcp' },
  ],
};
const NO_GOOGLE = { configured: true, mailbox: '', status: 'none', message: null };
const GOOGLE = { can_admin: true, workspace: null, pending: null, me: null, permissions: {}, oauth: { configured: true, source: 'env', redirect_uri: '', client_id: null } };
const hubspotRow = { id: 'api:t1', kind: 'api', name: 'HubSpot', detail: 'api.hubapi.com', way: 'Proxy', status: { tone: 'idle', text: 'Not checked' }, who: [], who_total: 0, needs_you: false, href: '#/tools/api/t1', service: 'hubspot', vendor: 'hubspot' };

function serve(record: SetupRecord, subs: unknown = READY) {
  answers = {
    'GET /api/v2/setup': { body: record },
    'GET /api/v2/model-subscriptions': { body: subs },
    'GET /api/v2/mail/google': { body: NO_GOOGLE },
    'GET /api/v2/google': { body: GOOGLE },
    'GET /api/v2/tool-index': { body: { rows: [], next: null } },
    'GET /api/v2/tool-templates': { body: CATALOG },
    'POST /api/v2/setup/complete': { body: { ...record, completed: record.completed ?? 'now', live_owed: false, needed: false } },
    'PUT /api/v2/setup': { body: record },
    'POST /api/v2/flow/ping': { body: { pinged: [] } },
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

describe('Setup in Tico’s chat, for a company a setup file made', () => {
  it('goes plan, Gmail, each named tool, invites, then live with its approved drafts; a skip outlives a reload', async () => {
    serve(FROM_FILE);
    const invited = (id: string) => ({ body: { ...FROM_FILE, company_import: { ...FROM_FILE.company_import!, people: PEOPLE.map((p) => (p.id === id ? { ...p, invited_at: 'now' } : p)) } } });
    answers['POST /api/v2/setup/company/people/priya/invite'] = invited('priya');
    let added = false;
    answers['POST /api/v2/api-tools'] = (body) => {
      added = (body as { key?: string }).key === 'pat-made-up';
      return { body: { id: 't1' } };
    };
    answers['GET /api/v2/tool-index'] = () => ({ body: { rows: added ? [hubspotRow] : [], next: null } });
    let router = show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    expect(await log().findByText(/4 approved drafts/)).toBeTruthy();
    // the plan is connected already: its card is done; Gmail is next, and nothing after it yet
    await log().findByText(/Connect Gmail/);
    expect(within(cardUnder(/Connect Claude or ChatGPT/)).getByText('Claude')).toBeTruthy();
    expect(await within(cardUnder(/Connect Gmail/)).findByRole('button', { name: 'Connect Google' })).toBeTruthy();
    expect(log().queryByText(/your tools/)).toBeNull();
    skipIn(cardUnder(/Connect Gmail/));

    // one card at a time, Gmail not among them; a tool the catalog does not know opens Tools
    const tools = await log().findByText(/your tools/);
    expect(tools.textContent).not.toMatch(/Gmail/);
    // a link, so a phone puts Tico's card down to show Tools
    expect((await within(cardUnder(/your tools/)).findByRole('link', { name: 'Open Tools' })).getAttribute('href')).toBe('/library/tools');
    expect(within(cardUnder(/your tools/)).queryByText('Linear')).toBeNull();
    skipIn(cardUnder(/your tools/));
    // a vendor with an MCP server signs in there
    expect(await within(cardUnder(/your tools/)).findByRole('button', { name: 'Connect Linear' })).toBeTruthy();

    // a reload keeps what was skipped
    router.unmount();
    queryClient.clear();
    queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'owner', slug: null });
    queryClient.setQueryData(configQuery.queryKey, { company_name: 'Acme', onboarding_needed: true } as never);
    router = show();
    const step = await screen.findByRole('button', { name: 'Connect Linear' });
    skipIn(step.closest('.setup-card') as HTMLElement);

    // a catalog service with no MCP server takes its key in place, once, and is done when Tools lists it
    fireEvent.click(await log().findByRole('button', { name: 'Connect HubSpot' }));
    fireEvent.change(log().getByLabelText('HubSpot key'), { target: { value: 'pat-made-up' } });
    fireEvent.click(log().getByRole('button', { name: 'Connect' }));
    expect(await log().findByText(/Invite Priya and Leo\?/)).toBeTruthy();
    expect(sent('POST', '/api/v2/api-tools')).toHaveLength(1);
    expect(sent('POST', '/api/v2/api-tools')[0]!.body).toMatchObject({ service: 'hubspot', auth_scheme: 'bearer', key: 'pat-made-up' });
    expect(within(cardUnder(/your tools/)).getAllByText('Skipped')).toHaveLength(2);
    expect(JSON.stringify(queryClient.getQueryCache().getAll().map((q) => q.state.data))).not.toContain('pat-made-up');

    // one invite at a time, only people with an email; Just me (Done once someone is invited) ends the step
    const invite = cardUnder(/Invite Priya and Leo/);
    expect(within(invite).queryByText('Sam Lee')).toBeNull();
    fireEvent.click(within(invite).getAllByRole('button', { name: 'Invite' })[0]!);
    expect(await within(invite).findByText('Invited')).toBeTruthy();
    expect(sent('POST', '/api/v2/setup/company/people/priya/invite')[0]!.body).toEqual({ email: 'priya@acme.example' });
    fireEvent.click(within(cardUnder(/Invite Priya and Leo/)).getByRole('button', { name: 'Done' }));

    // every step settled: live on Tasks, with nothing more to press
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks'));
    expect(sent('POST', '/api/v2/setup/company/people/leo/invite')).toHaveLength(0);
    expect(calls.some((c) => c.path.includes('/people/sam/'))).toBe(false);
    // the file made the team: going live lays nothing out, and its agents are asked for what they still need
    expect(sent('PUT', '/api/v2/setup')).toHaveLength(0);
    expect(sent('POST', '/api/v2/setup/complete')[0]!.body).toEqual({});
    expect(sent('POST', '/api/v2/flow/ping')[0]!.body).toEqual({ scope: 'setup' });
    // what was said stays above Tico's chat, live with the approved drafts' count
    const kept = renderHook(() => useSetupTranscript()).result.current;
    expect(wentLive(kept)).toBe(true);
    expect(kept.find((m) => m.id === 'tmp:setup:live')?.body).toMatch(/4 approved drafts/);
    expect(kept.map((m) => m.created_at)).toEqual([...kept.map((m) => m.created_at)].sort());
  });

  it('an agent’s declaration of a tool is not a connection, and any tool id draws its card', async () => {
    const tools = [
      { id: 'linear', name: 'Linear' },
      { id: 'constructor', name: 'Constructor' },
    ];
    serve({ ...FROM_FILE, company_import: { ...FROM_FILE.company_import!, tools } });
    answers['GET /api/v2/mail/google'] = { body: { ...NO_GOOGLE, status: 'connected', mailbox: 'me@acme.example' } };
    answers['GET /api/v2/tool-index'] = { body: { rows: [{ ...hubspotRow, id: 'declared:linear', kind: 'declared', service: 'linear', vendor: 'linear', status: { tone: 'ok', text: 'Ready' } }], next: null } };
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    expect(await log().findByRole('button', { name: 'Connect Linear' })).toBeTruthy();
    skipIn(cardUnder(/your tools/));
    expect(await within(cardUnder(/your tools/)).findByText('Constructor')).toBeTruthy();
  });

  it('Slack and GitHub, always listed for an owner, are connected only when on', async () => {
    const tools = [
      { id: 'slack', name: 'Slack' },
      { id: 'github', name: 'GitHub' },
    ];
    const off = { status: { tone: 'idle', text: 'Off' }, requestable: false };
    serve({ ...FROM_FILE, company_import: { ...FROM_FILE.company_import!, tools } });
    answers['GET /api/v2/mail/google'] = { body: { ...NO_GOOGLE, status: 'connected', mailbox: 'me@acme.example' } };
    answers['GET /api/v2/tool-index'] = {
      body: {
        rows: [
          { ...hubspotRow, ...off, id: 'slack', kind: 'slack', name: 'Slack', service: 'slack', vendor: 'slack' },
          { ...hubspotRow, ...off, id: 'github', kind: 'github', name: 'GitHub', service: 'github', vendor: 'github' },
        ],
        next: null,
      },
    };
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    expect(await log().findByText('Slack isn’t on this server yet')).toBeTruthy();
    skipIn(cardUnder(/your tools/));
    expect(await within(cardUnder(/your tools/)).findByRole('link', { name: 'Open Tools' })).toBeTruthy();
    expect(within(cardUnder(/your tools/)).queryByText('Connected')).toBeNull();
  });

  it('a Google sign-in that came back refused says why on the Gmail card', async () => {
    serve(FROM_FILE);
    answers['GET /api/v2/mail/google'] = { body: { ...NO_GOOGLE, status: 'failed', message: 'redirect_uri_mismatch' } };
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    const gmail = await waitFor(() => cardUnder(/Connect Gmail/));
    expect(await within(gmail).findByText('redirect_uri_mismatch')).toBeTruthy();
    expect(within(gmail).getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('a vendor sign-in that does not start falls back to its key, with why', async () => {
    serve({ ...FROM_FILE, company_import: { ...FROM_FILE.company_import!, tools: [{ id: 'linear', name: 'Linear' }] } });
    answers['GET /api/v2/mail/google'] = { body: { ...NO_GOOGLE, status: 'connected', mailbox: 'me@acme.example' } };
    answers['POST /api/v2/mcp-tools/probe'] = refusal(422, 'unreachable', 'That server did not answer');
    show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    const connect = await log().findByRole('button', { name: 'Connect Linear' });
    await waitFor(() => expect((connect as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(connect);
    expect(await log().findByLabelText('Linear key')).toBeTruthy();
    expect(log().getByText('That server did not answer')).toBeTruthy();
    expect(sent('POST', '/api/v2/mcp-tools')).toHaveLength(0);
  });

  it('a 0.4 file shows no tool cards, and a Gmail already connected is done: no one to invite goes straight to live', async () => {
    serve({ ...FROM_FILE, company_import: { fingerprint: 'f2', drafts: { waiting: 2 }, people: [{ id: 'sam', name: 'Sam Lee' }] } });
    answers['GET /api/v2/mail/google'] = { body: { ...NO_GOOGLE, status: 'connected', mailbox: 'me@acme.example' } };
    const router = show();
    await screen.findByRole('log', { name: 'Setup with Tico' });
    expect(await within(await waitFor(() => cardUnder(/Connect Gmail/))).findByText('me@acme.example')).toBeTruthy();
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks'));
    expect(log().queryByText(/your tools/)).toBeNull();
    expect(log().queryByText(/Invite/)).toBeNull();
    expect(renderHook(() => useSetupTranscript()).result.current.find((m) => m.id === 'tmp:setup:live')?.body).not.toMatch(/approved/);
  });
});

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
    // no file: no tools, no one to invite. The finish itself hands the setup to Tico (the server says it once Tico
    // runs): nothing is sent from here that a reload could lose
    await waitFor(() => expect(sent('POST', '/api/v2/setup/complete')).toHaveLength(1));
    expect(log().queryByText(/your tools|Invite/)).toBeNull();
    expect(sent('POST', '/api/v2/setup/complete')[0]!.body).toEqual({ hand_off: true });
    expect(sent('POST', '/api/v2/assistant/messages')).toHaveLength(0);
    // no seat starts on a guess: Tico asks what winning looks like, then hires; the chart's off teams stay off
    expect(sent('PUT', '/api/v2/setup')[0]!.body).toMatchObject({ answers: { first_job: 'none', teams_off: ['Product'] }, selected: {} });
    expect(sent('POST', '/api/v2/flow/ping')).toHaveLength(0);
    expect(wentLive(renderHook(() => useSetupTranscript()).result.current)).toBe(false);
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
