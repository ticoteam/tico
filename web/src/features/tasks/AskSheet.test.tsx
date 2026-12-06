import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRouteWithContext, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { flowQuery } from '@/features/tasks/routing';
import { Route as tasksRoute } from '@/routes/tasks.index';

vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn(() => () => {}) }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

/* An ask with no task (an access request, a key, a paused agent) is one For you row that opens a small sheet over For
   you: answered there, each button busy until the server takes it, and closing it leaves For you as it was. Made-up
   rows only; every answer is stubbed. */

const ME = 'human:me';
const SINCE = '2026-11-20T09:00:00Z';
const TASK = { id: 't7', number: 7, title: 'Ship the export', pipeline_id: 'eng', stage_id: 's1', owner_id: 'bot:qa', late: false, stuck: false };
const ASK = { id: 'v1:t7', kind: 'ask', task_id: 't7', line: 'Ship it?', since: SINCE, task: TASK };
const ACCESS = {
  kind: 'access',
  id: 'access:r1',
  from_id: 'bot:infra',
  line: 'Infrastructure Owner asks for tfront · Read',
  since: SINCE,
  access: { id: 'r1', state: 'open', subject: 'bot:infra', subject_name: 'Infrastructure Owner', resource_type: 'repository', resource_name: 'tfront', level: 'read', why: 'To compare release diffs' },
};
const KEY = {
  kind: 'key',
  id: 'key:k1',
  from_id: 'bot:ads',
  line: 'Ad Owner needs a Meta Page token',
  since: SINCE,
  key: { id: 'k1', title: 'Ad Owner needs a Meta Page token', label: 'the Meta Page', env: 'META_TOKEN', format: '', help_url: '', kind: 'api_key' },
};
const PAUSED = { kind: 'paused', id: 'paused:abc', line: 'Reviewer 1 is paused', since: SINCE, bots: ['bot:rev1'], task_ids: ['t8', 't9'], task: { ...TASK, id: 't8', number: 8, title: 'Review the copy' } };
const NO_COMPUTER = { ...PAUSED, id: 'paused:def', line: 'Reviewer 1 has no computer', href: '#/settings/computers' };
// the company's own pause: one row for every agent it stops, and no page that fixes it
const COMPANY = { kind: 'paused', id: 'paused:co', line: 'The company is paused', since: SINCE, bots: ['bot:rev1', 'bot:ads'], task_ids: ['t8', 't9', 't10'], task: PAUSED.task };
const ACTORS = [
  { id: 'bot:infra', kind: 'agent', name: 'Infrastructure Owner', slug: 'infra' },
  { id: 'bot:ads', kind: 'agent', name: 'Ad Owner', slug: 'ads' },
  { id: 'bot:rev1', kind: 'agent', name: 'Reviewer 1', slug: 'rev1' },
];

let needs: unknown[] = [];
let pauseState = 'paused';
let company = { paused: true, can_control: true };
let posts: { url: string; body: unknown }[] = [];
// a POST held until the test lets it answer: the server has not taken it yet
let held: { url: string; let: () => void }[] = [];
let holdPosts = false;

function show(at: string) {
  const root = createRootRouteWithContext<{ queryClient: typeof queryClient }>()({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => undefined} />
        <Outlet />
      </>
    ),
  });
  const routeTree = root.addChildren([tasksRoute.update({ getParentRoute: () => root, id: '/tasks/', path: '/tasks/' } as never)]);
  const router = createRouter({ routeTree, context: { queryClient }, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const askOf = (router: ReturnType<typeof show>) => (router.state.location.search as { ask?: unknown }).ask;
const sheet = () => screen.findByRole('dialog');
const letHeld = async () => {
  const now = held;
  held = [];
  await act(async () => now.forEach((h) => h.let()));
};

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  needs = [ACCESS, KEY, PAUSED, ASK];
  pauseState = 'paused';
  company = { paused: true, can_control: true };
  posts = [];
  held = [];
  holdPosts = false;
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: ME, email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId: Object.fromEntries(ACTORS.map((a) => [a.id, a])) });
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const reply = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    // For you asks Tico to sort it as it opens: not an answer
    if (init?.method === 'POST') {
      posts.push({ url: u.pathname, body: JSON.parse(String(init.body ?? '{}')) });
      if (holdPosts) await new Promise<void>((resolve) => held.push({ url: u.pathname, let: resolve }));
      // the server took it: the ask leaves Needs you
      if (u.pathname === '/api/v2/access-requests/r1/grant') {
        needs = needs.filter((n) => n !== ACCESS);
        return reply({ state: 'granted', level: 'read' });
      }
      if (u.pathname === '/api/v2/credential-requests/k1/save') {
        needs = needs.filter((n) => n !== KEY);
        return reply({ ok: true });
      }
      if (u.pathname === '/api/v2/company/resume') {
        needs = needs.filter((n) => n !== COMPANY);
        company = { ...company, paused: false };
        return reply({ paused: false });
      }
      if (u.pathname === '/api/v2/bots/rev1/control') {
        needs = needs.filter((n) => n !== PAUSED);
        pauseState = 'active';
        return reply({ ok: true });
      }
      return reply({});
    }
    if (u.pathname === '/api/v2/needs-you' && u.searchParams.has('limit')) return reply({ actor: ME, items: needs, next: null });
    if (u.pathname === '/api/v2/inbox') return reply({ items: [], next_cursor: null, counts: { main: 0, hidden: 0, snoozed: 0, capped: false, lanes: { tasks: 0, threads: 0, mail: 0 } } });
    if (u.pathname === '/api/v2/pipelines') return reply({ pipelines: [{ id: 'eng', name: 'Engineering', stages: [{ id: 's1', name: 'Inbox' }] }] });
    if (u.pathname === '/api/v2/bots/rev1/pause-state') return reply({ state: pauseState, revision: 3, can_control: true });
    if (u.pathname === '/api/v2/company/pause') return reply(company);
    return reply({});
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('For you: an ask with no task opens its sheet', () => {
  it('an access request: who asks, what and why, then Deny and Grant; Grant stays busy until the server takes it, and the sheet closes onto For you', async () => {
    const router = show('/tasks');
    fireEvent.click(await screen.findByTitle('Read access to tfront'));
    const dialog = await sheet();
    expect(askOf(router)).toBe('access:r1');
    expect(within(dialog).getByRole('heading', { name: 'Read access to tfront' })).toBeTruthy();
    expect(within(dialog).getByText('Infrastructure Owner')).toBeTruthy();
    expect(within(dialog).getByText('To compare release diffs')).toBeTruthy();
    // For you is still drawn under it
    expect(screen.getByTitle('Ship it?')).toBeTruthy();

    holdPosts = true;
    const grant = within(dialog).getByRole('button', { name: 'Grant' });
    fireEvent.click(grant);
    await waitFor(() => expect(posts.map((p) => p.url)).toEqual(['/api/v2/access-requests/r1/grant']));
    // not taken yet: Grant is busy, Deny waits, and the sheet stays open
    expect(grant.getAttribute('aria-busy')).toBe('true');
    expect((within(dialog).getByRole('button', { name: 'Deny' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(screen.getByTitle('Read access to tfront')).toBeTruthy();

    await letHeld();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(screen.queryByTitle('Read access to tfront')).toBeNull());
    expect(askOf(router)).toBeUndefined();
    expect(router.state.location.pathname).toBe('/tasks');
    expect(screen.getByTitle('Ship it?')).toBeTruthy();
  });

  it('a key: a password field and Save key securely, busy until saved; the key goes to its own route alone', async () => {
    show('/tasks');
    fireEvent.click(await screen.findByTitle('Ad Owner needs a Meta Page token'));
    const dialog = await sheet();
    expect(within(dialog).getByText('Ad Owner')).toBeTruthy();
    expect(within(dialog).getByText('For the Meta Page')).toBeTruthy();
    const save = within(dialog).getByRole('button', { name: 'Save key securely' }) as HTMLButtonElement;
    expect(save.disabled).toBe(true); // nothing typed yet
    const field = within(dialog).getByLabelText('Key') as HTMLInputElement;
    expect(field.type).toBe('password');
    fireEvent.change(field, { target: { value: ' EAAB-secret ' } });
    // the key is the browser's alone: never written back as the field's value attribute
    expect(field.getAttribute('value')).toBeNull();
    expect(save.disabled).toBe(false);

    holdPosts = true;
    fireEvent.click(save);
    await waitFor(() => expect(posts).toEqual([{ url: '/api/v2/credential-requests/k1/save', body: { value: 'EAAB-secret' } }]));
    expect(save.getAttribute('aria-busy')).toBe('true');
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(field.value).toBe(''); // emptied as it was sent

    await letHeld();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(screen.queryByTitle('Ad Owner needs a Meta Page token')).toBeNull());
  });

  it('a paused agent: why, how many tasks wait on it, and Resume, busy until Needs you no longer lists it', async () => {
    const router = show('/tasks');
    fireEvent.click(await screen.findByTitle('Reviewer 1 is paused'));
    const dialog = await sheet();
    expect(within(dialog).getByText('2 tasks wait on it')).toBeTruthy();
    const resume = await within(dialog).findByRole('button', { name: 'Resume' });

    holdPosts = true;
    fireEvent.click(resume);
    await waitFor(() => expect(posts.map((p) => p.url)).toEqual(['/api/v2/bots/rev1/control']));
    expect(posts[0]?.body).toMatchObject({ action: 'resume', expected_revision: 3 });
    // the agent's pause read flips at once, yet Resume stays in the sheet, busy, until the server answers
    await waitFor(() => expect(queryClient.getQueryData<{ state: string }>(['team', 'pause', 'rev1'])?.state).toBe('active'));
    const still = within(dialog).getByRole('button', { name: 'Resume' });
    expect(still.getAttribute('aria-busy')).toBe('true');
    expect(within(dialog).queryByRole('link')).toBeNull();

    await letHeld();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(screen.queryByTitle('Reviewer 1 is paused')).toBeNull());
    expect(askOf(router)).toBeUndefined();
  });

  it('an agent with no computer has no Resume: the sheet opens its settings instead', async () => {
    needs = [NO_COMPUTER, ASK];
    pauseState = 'active';
    show('/tasks');
    fireEvent.click(await screen.findByTitle('Reviewer 1 has no computer'));
    const dialog = await sheet();
    expect(within(dialog).getByText('2 tasks wait on it')).toBeTruthy();
    const settings = within(dialog).getByRole('link', { name: 'Open settings' });
    expect(settings.getAttribute('href')).toBe('/settings/computers');
    await waitFor(() => expect(queryClient.getQueryData(['team', 'pause', 'rev1'])).toBeTruthy());
    expect(within(dialog).queryByRole('button', { name: 'Resume' })).toBeNull();
  });

  it('closing the sheet returns to For you as it was: the address drops the ask, the list and its scroll stay, and Back reopens nothing', async () => {
    const scrolled = vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
    const router = show('/tasks');
    const row = await screen.findByTitle('Read access to tfront');
    scrolled.mockClear(); // the page's own first draw
    fireEvent.click(row);
    await sheet();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(askOf(router)).toBeUndefined();
    expect(router.state.location.pathname).toBe('/tasks');
    expect(screen.getByTitle('Read access to tfront')).toBeTruthy();
    expect(screen.getByTitle('Ship it?')).toBeTruthy();
    expect(scrolled).not.toHaveBeenCalled();
    expect(posts).toEqual([]); // closing answers nothing
    // opening was one step, closing replaced it: Back leaves For you's step before it, with no sheet
    await act(async () => router.history.back());
    await waitFor(() => expect(router.state.location.search).toEqual({}));
    expect(screen.queryByRole('dialog')).toBeNull();
    scrolled.mockRestore();
  });

  it("the company's own pause: Resume lifts it for an owner or admin, busy until the server takes it", async () => {
    needs = [COMPANY, ASK];
    show('/tasks');
    fireEvent.click(await screen.findByTitle('The company is paused'));
    const dialog = await sheet();
    expect(within(dialog).getByText('3 tasks wait on it')).toBeTruthy();
    const resume = await within(dialog).findByRole('button', { name: 'Resume' });

    holdPosts = true;
    fireEvent.click(resume);
    await waitFor(() => expect(posts.map((p) => p.url)).toEqual(['/api/v2/company/resume']));
    expect(within(dialog).getByRole('button', { name: 'Resume' }).getAttribute('aria-busy')).toBe('true');
    expect(screen.getByRole('dialog')).toBeTruthy();

    await letHeld();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(screen.queryByTitle('The company is paused')).toBeNull());
  });

  it("the company's own pause offers no Resume to someone who may not lift it, and no agent's own Resume", async () => {
    needs = [COMPANY, ASK];
    company = { paused: true, can_control: false };
    show('/tasks');
    fireEvent.click(await screen.findByTitle('The company is paused'));
    const dialog = await sheet();
    expect(await within(dialog).findByText('The owner or an admin can resume the company')).toBeTruthy();
    expect(within(dialog).queryByRole('button', { name: 'Resume' })).toBeNull();
    expect(queryClient.getQueryData(['team', 'pause', 'rev1'])).toBeUndefined();
  });

  it('a link to an ask a kept read does not have yet waits for a fresh read, which opens it', async () => {
    // For you was read before the key was asked for, and that read is still kept
    needs = [ACCESS, ASK];
    await queryClient.fetchQuery(flowQuery);
    needs = [ACCESS, KEY, ASK];
    const router = show('/tasks?ask=key%3Ak1');
    const dialog = await sheet();
    expect(within(dialog).getByRole('heading', { name: 'Ad Owner needs a Meta Page token' })).toBeTruthy();
    expect(askOf(router)).toBe('key:k1');
  });

  it('a link to an ask opens its sheet over For you; a link to one no longer waiting opens For you alone', async () => {
    const router = show('/tasks?ask=key%3Ak1');
    const dialog = await sheet();
    expect(within(dialog).getByRole('heading', { name: 'Ad Owner needs a Meta Page token' })).toBeTruthy();
    expect(screen.getByTitle('Ship it?')).toBeTruthy();
    cleanup();

    const gone = show('/tasks?ask=access%3Aold');
    expect(await screen.findByTitle('Ship it?')).toBeTruthy();
    await waitFor(() => expect(askOf(gone)).toBeUndefined());
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(askOf(router)).toBe('key:k1');
  });
});
