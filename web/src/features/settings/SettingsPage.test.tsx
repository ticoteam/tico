import { notifyManager, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import type { DirectoryView } from '@/api/schema';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { clearHeld, heldCount, noteView, queryClient, recentViewsNow, setRecentHere } from '@/data';
import { hold } from '@/data/held';
import { Toasts } from '@/kit/Toast';
import { readPref, writePref } from '@/prefs';
import { Route as settingsRoute } from '@/routes/settings.$section';
import { Providers } from './Providers';
import { run } from '@/actions/run';
import { Account, General, People, Security } from './Basics';
import { BILLING, firstMenu, loadSection } from './main';
import { AddPersonButton } from './People';
import {
  accessQuery,
  contactTypeQuery,
  contactTypesQuery,
  historyQuery,
  humansQuery,
  screeningQuery,
  sleepQuery,
  subscriptionsQuery,
  type AccessFull,
  type AccessView,
} from './queries';
import { ContactFields } from './Catalog';
import { SettingsPage } from './SettingsPage';
import { listedPlan, plansList } from './subscriptionFixture';

// jsdom has no layout: the list draws every row, and End stands for reaching its end.
vi.mock('@/kit/VirtualList', () => ({
  VirtualList: <T,>({ items, getKey, renderItem, label, onReachEnd }: { items: readonly T[]; getKey: (t: T) => string; renderItem: (t: T, i: number) => ReactNode; label?: string; onReachEnd?: () => void }) => (
    <div role="list" aria-label={label}>
      {items.map((t, i) => (
        <div key={getKey(t)}>{renderItem(t, i)}</div>
      ))}
      <button type="button" onClick={onReachEnd}>
        End
      </button>
    </div>
  ),
}));
vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

type Reply = { status: number; body: unknown };
let sent: { url: string; method: string; body: unknown }[] = [];
let read: string[] = [];
/** Anything `reply` leaves (undefined) answers 200 with {}. */
function serve(reply: (url: string, method: string) => Reply | Promise<Reply> | undefined = () => undefined) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method === 'GET') read.push(String(url));
    else sent.push({ url: String(url), method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = (await reply(String(url), method)) ?? (String(url) === '/api/v2/directory' ? ok(NO_DIRECTORY) : ok({}));
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

const ok = (body: unknown): Reply => ({ status: 200, body });

/** No directory connected, as the server answers it: every field there, at its empty value. */
const NO_DIRECTORY: DirectoryView = {
  source: '',
  confirmed: false,
  credentials: { entra: { configured: false, hint: '' }, google: { configured: false, hint: '' } },
  filter: { domains: [], groups: [], org_units: [] },
  interval_minutes: 360,
  last: {},
  mass_leave_limit: 10,
  revision: 0,
  scim: { created_at: '', enabled: false, url: '' },
};

/** `load`: the route's loader; what it throws goes to the router's error component (the app's is the shell's PageFault). */
function show(node: ReactNode, at: string, load?: () => unknown) {
  const root = createRootRoute({
    loader: load,
    errorComponent: () => <p>The router’s fault page</p>,
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        {node}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}

const CONFIG = { company_name: 'Sample Co', owner_email: 'owner@example.test', version: '0.0.1', app_name: 'Tico', public_url: '' };

const ACCESS: AccessView = {
  owner: { email: 'owner@example.test', person: 'p1' },
  people: [
    { id: 'p1', name: 'Ana Test', email: 'ana@example.test', left: false, owner: true, role: 'admin', sign_in: true },
    { id: 'p2', name: 'Ben Sample', email: 'ben@example.test', left: false, owner: false, role: 'member', sign_in: false },
  ],
  allowed: [],
  allowed_domains: [],
  revision: 1,
  rules: { bot_reports_direct: true },
  you: 'owner',
  invites: {},
  invite_email: true,
};

/** People with someone who left, joining by domain, and an agent limit: what the owner's People and General read. */
const FULL: AccessFull = {
  ...ACCESS,
  owner: { email: 'ana@example.test', person: 'p1' },
  people: [...ACCESS.people, { id: 'p3', name: 'Cal Former', email: 'cal@example.test', left: true, owner: false, role: 'member', sign_in: false, removable: true }],
  allowed: ['ben@example.test'],
  allowed_domains: ['other.test'],
  revision: 4,
  home_domain: 'example.test',
  join: 'admin',
  member_bot_limit: 3,
};
/** The server with `FULL` as its access list. */
const serveFull = (reply: (url: string, method: string) => Reply | undefined = () => undefined) =>
  serve((url, method) => reply(url, method) ?? (url === '/api/v2/access' ? ok(FULL) : undefined));

const unfold = async (name: string) => {
  const region = await screen.findByRole('region', { name });
  fireEvent.click(within(region).getAllByRole('button', { expanded: false })[0] as HTMLElement);
  return region;
};

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
  // An observer's queued notification must run before jsdom tears down the React window.
  notifyManager.setScheduler(queueMicrotask);
});
beforeEach(() => {
  sent = [];
  read = [];
  localStorage.clear();
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:p1', email: 'ana@example.test', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(['config'], CONFIG);
});
afterEach(() => vi.unstubAllGlobals());

describe('Settings', () => {
  it('keeps the owner’s Add person button visible under the phone styles', async () => {
    // Load the shipped styles because Vitest skips CSS imports.
    const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
    const here = import.meta.url;
    const styles = document.createElement('style');
    styles.textContent = fs.readFileSync(new URL('../../pagekinds/pagekinds.css', here), 'utf8')
      + fs.readFileSync(new URL('./settings.css', here), 'utf8');
    document.head.append(styles);
    document.documentElement.dataset.layout = 'cards';
    try {
      serveFull();
      queryClient.setQueryData(accessQuery.queryKey, FULL);
      show(<SettingsPage section="people" />, '/settings/people');
      const add = await screen.findByText('Add person', { exact: true });
      for (let element: HTMLElement | null = add; element; element = element.parentElement) {
        expect(getComputedStyle(element).display).not.toBe('none');
      }
      expect(getComputedStyle(add).visibility).toBe('visible');
    } finally {
      delete document.documentElement.dataset.layout;
      styles.remove();
    }
  });

  it('offers Social in the Settings navigation and opens its Gateway setup state', async () => {
    serve((url) => url === '/api/v2/social/status' ? ok({ gateway_connected: false, configured: false, accounts_count: 0 }) : undefined);
    show(<SettingsPage section="social" />, '/settings/social');
    const link = await screen.findByRole('link', { name: 'Social', current: 'page' });
    expect(link.getAttribute('href')).toBe('/settings/social');
    expect((await screen.findByRole('link', { name: 'Open Providers' })).getAttribute('href')).toBe('/settings/providers');
  });

  const LINKED = { company: { id: 'c1', name: 'Acme' } };
  const ALONE = { company: null };
  it.each([
    ['its own server, neither linked nor on Tico Gateway', {}, ALONE, false, false],
    ['its own server on Tico Gateway', {}, ALONE, true, true],
    ['its own server linked to its Tico company', {}, LINKED, false, true],
    ['a server Tico runs', { hosted: 'cloud' }, ALONE, false, true],
  ])('lists Billing by where it applies: %s', async (_name, config, link, connected, listed) => {
    let answer = () => {};
    const known = new Promise<void>((resolve) => (answer = resolve));
    serve(async (url) => {
      if (url === '/api/v2/company/server-connection') return known.then(() => ok(link));
      if (url === '/api/v2/providers/gateway') return known.then(() => ok({ connected }));
      return ok(url.startsWith('/api/v2/billing') ? { state: 'no_gateway' } : {});
    });
    queryClient.setQueryData(['config'], { ...CONFIG, ...config });
    show(<SettingsPage section="billing" />, '/settings/billing');
    // its address opens cleanly either way
    expect(await screen.findByText('Billing is not set up here')).toBeTruthy();
    const own = !('hosted' in config);
    expect(screen.queryByRole('link', { name: 'Link company' })?.getAttribute('href')).toBe(own ? '/settings/general?open=setting:tico-company' : undefined);
    // nothing flashes in the list while neither is known
    expect(!!screen.queryByRole('link', { name: 'Billing' })).toBe(!own);
    await act(async () => answer());
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(!!screen.queryByRole('link', { name: 'Billing' })).toBe(listed);
    expect(screen.getByRole('link', { name: 'General' })).toBeTruthy();
  });

  it('lists Billing at once where this device last knew it listed, and takes it out only once that is known to be over', async () => {
    let answer = () => {};
    const known = new Promise<void>((resolve) => (answer = resolve));
    serve((url) => {
      if (url === '/api/v2/company/server-connection') return known.then(() => ok(ALONE));
      if (url === '/api/v2/providers/gateway') return known.then(() => ok({ connected: false }));
      return url.startsWith('/api/v2/billing') ? ok({ state: 'no_gateway' }) : undefined;
    });
    queryClient.setQueryData(['config'], CONFIG);
    writePref(BILLING, true);
    show(<SettingsPage section="billing" />, '/settings/billing');
    expect(await screen.findByRole('link', { name: 'Billing' })).toBeTruthy();
    await act(async () => answer());
    await waitFor(() => expect(screen.queryByRole('link', { name: 'Billing' })).toBeNull());
    expect(readPref(BILLING, true)).toBe(false);
  });

  it('waits for what says so the first time on a device, and never after', async () => {
    serve((url) => {
      if (url === '/api/v2/company/server-connection') return ok(LINKED);
      if (url === '/api/v2/providers/gateway') return ok({ connected: false });
      return url.startsWith('/api/v2/billing') ? ok({ state: 'no_gateway' }) : undefined;
    });
    queryClient.setQueryData(['config'], CONFIG);
    await firstMenu(queryClient);
    show(<SettingsPage section="billing" />, '/settings/billing');
    await screen.findByRole('link', { name: 'General' });
    expect(screen.getByRole('link', { name: 'Billing' })).toBeTruthy();
    expect(readPref(BILLING, false)).toBe(true);
    expect(firstMenu(queryClient)).toBeUndefined();
  });

  it('asks nothing of the company link for a member, who may not read it', async () => {
    serve((url) => (url === '/api/v2/access' ? ok({ ...ACCESS, you: 'member' }) : url === '/api/v2/providers/gateway' ? ok({ connected: false }) : undefined));
    queryClient.setQueryData(['me'], { id: 'human:p2', email: 'ben@example.test', role: 'human', slug: null });
    show(<SettingsPage section="changelog" />, '/settings/changelog');
    await waitFor(() => expect(read).toContain('/api/v2/providers/gateway'));
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(read).toContain('/api/v2/access');
    expect(read).not.toContain('/api/v2/company/server-connection');
    expect(screen.queryByRole('link', { name: 'Billing' })).toBeNull();
  });

  it('draws a person in the colour the rest of the app gives them', async () => {
    serve();
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    const ana = { id: 'human:p1', kind: 'person', name: 'Ana Test', hue: 210 };
    queryClient.setQueryData(['directory'], { actors: [ana], byId: { 'human:p1': ana } });
    show(<SettingsPage section="people" />, '/settings/people');
    const row = await screen.findByTitle('Ana Test');
    expect(row.querySelector<HTMLElement>('.av')?.style.getPropertyValue('--h')).toBe('210');
  });

  it('a person row opens that person in the address, with their role to change @s1073', async () => {
    serve();
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    show(<SettingsPage section="people" />, '/settings/people');
    const row = await screen.findByTitle('Ben Sample');
    expect(row.getAttribute('href')).toBe('/settings/people?open=p2');
  });

  it('General leaves out Reports to Tico support when support is off on this server', async () => {
    serve((url) => (url === '/api/v2/company/server-connection' ? ok({ company: null }) : url.startsWith('/api/v2/access') ? ok(ACCESS) : ok({ pages: {} })));
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    queryClient.setQueryData(['config'], { ...CONFIG, support_on: false });
    show(<SettingsPage section="general" />, '/settings/general');
    expect(await screen.findByRole('region', { name: 'Tico company' })).toBeTruthy();
    expect(screen.queryByRole('switch', { name: 'Reports to Tico support' })).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('General keeps a place for Agents while its access is read', async () => {
    let answer!: (r: Reply) => void;
    serve((url) => (url.startsWith('/api/v2/access') ? new Promise<Reply>((r) => (answer = r)) : ok({ pages: {} })));
    show(<SettingsPage section="general" />, '/settings/general');
    await screen.findByRole('region', { name: 'Company' });
    // Page owners is read by now: the place kept is the one for Agents
    await act(async () => {});
    await waitFor(() => expect(queryClient.isFetching({ predicate: (q) => q.queryKey[0] !== accessQuery.queryKey[0] })).toBe(0));
    expect(document.querySelectorAll('.stage.is-skeleton')).toHaveLength(1);
    answer(ok(ACCESS));
    expect(await screen.findByRole('switch', { name: 'Reports to Tico support' })).toBeTruthy();
    await waitFor(() => expect(document.querySelector('.stage.is-skeleton')).toBeNull());
  });

  it('a switch shows at once and is taken back when the server refuses @s1072', async () => {
    let refuse!: () => void;
    serve((url, method) => {
      if (method === 'PUT' && url.endsWith('/api/v2/access/rules'))
        return new Promise<Reply>((r) => (refuse = () => r({ status: 403, body: { error: { code: 'forbidden', detail: 'Owners only' } } })));
      if (url.startsWith('/api/v2/access')) return { status: 200, body: ACCESS };
      return { status: 200, body: { pages: {} } };
    });
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    show(<SettingsPage section="general" />, '/settings/general');
    const sw = await screen.findByRole('switch', { name: 'Reports to Tico support' });
    expect(sw.getAttribute('aria-checked')).toBe('true');
    fireEvent.click(sw);
    await waitFor(() => expect(screen.getByRole('switch', { name: 'Reports to Tico support' }).getAttribute('aria-checked')).toBe('false'));
    expect(sent[0]).toMatchObject({ url: '/api/v2/access/rules', method: 'PUT', body: { bot_reports_direct: false, health_monitor_reports: false } });
    await waitFor(() => expect(refuse).toBeTypeOf('function'));
    await act(async () => refuse());
    await waitFor(() => expect(screen.getByRole('switch', { name: 'Reports to Tico support' }).getAttribute('aria-checked')).toBe('true'));
    // The short words first, the server's reason second.
    const reason = await screen.findByText('Owners only');
    expect(reason.parentElement?.textContent).toBe("Couldn't save: Owners only");
  });

  it('keeps the section list up and shows an inline fault with Try again when a section fails to load', async () => {
    let calls = 0;
    serve((url) => {
      if (!url.startsWith('/api/v2/history')) return undefined;
      calls += 1;
      return calls <= 2
        ? { status: 422, body: { error: { code: 'timeout', detail: 'History stopped' } } }
        : ok({ items: [], names: {}, next: null });
    });
    show(<SettingsPage section="status" statusView="history" />, '/settings/status?view=history', () => loadSection(queryClient, 'status', 'history'));
    expect(await screen.findByText("Status didn't load · request refused")).toBeTruthy();
    // The section list stays beside the fault so the person can still switch sections or retry.
    expect(screen.getByRole('link', { name: 'General' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Nothing yet')).toBeTruthy();
  });

  it('opens the task, rule or agent a History row is about, and draws no link on one about nothing', async () => {
    const row = (id: string, kind: string, rest: object) => ({ id, at: '2026-09-01T10:00:00.000Z', actor: 'human:p1', kind, result: 'done', ...rest });
    serve((url) =>
      url.startsWith('/api/v2/history')
        ? ok({
            items: [
              row('1', 'run', { subject: 'Count the boxes', link: '/api/runs/a1/log', task: { id: 't1', title: 'Count the boxes' } }),
              row('2', 'run', { subject: 'No task', link: '/api/runs/a2/log' }),
              row('3', 'change', { subject: 'Rule: Ask first', link: '#/rules' }),
              row('4', 'permission.changed', { subject: 'Ops', link: '#/bot/ops' }),
              row('5', 'change', { subject: 'Change', link: '' }),
            ],
            names: {},
            next: null,
          })
        : undefined,
    );
    show(<SettingsPage section="status" statusView="history" />, '/settings/status?view=history', () => loadSection(queryClient, 'status', 'history'));
    const list = await screen.findByRole('list', { name: 'History' });
    expect(within(list).getAllByRole('link').map((a) => a.getAttribute('href'))).toEqual(['/task/t1', '/rules', '/team/ops']);
    expect(within(list).getAllByTitle(/^human:p1, /)).toHaveLength(5);
  });

  it('loads a slow section in place without blocking the Settings nav or fetching access until searching', async () => {
    let finish!: (reply: Reply) => void;
    serve((url) => {
      if (url.startsWith('/api/v2/history')) return new Promise<Reply>((resolve) => (finish = resolve));
      return undefined;
    });
    expect(loadSection(queryClient, 'status', 'history')).toBeUndefined();
    show(<SettingsPage section="status" statusView="history" />, '/settings/status?view=history', () => loadSection(queryClient, 'status', 'history'));
    // The nav renders at once while only the section body waits on History.
    expect(await screen.findByRole('link', { name: 'General' })).toBeTruthy();
    expect(screen.getByRole('status', { name: 'Loading' })).toBeTruthy();
    expect(read.some((url) => url.startsWith('/api/v2/access'))).toBe(false);
    await act(async () => finish(ok({ items: [], names: {}, next: null })));
    expect(await screen.findByText('Nothing yet')).toBeTruthy();
  });

  it('does not say nothing is found before it knows whether an admin asks, and hides head actions while loading', async () => {
    let finishAccess!: (reply: Reply) => void;
    let finishHealth!: (reply: Reply) => void;
    queryClient.setQueryData(['me'], { id: 'human:p2', email: 'ben@example.test', role: 'human' });
    serve((url) => {
      if (url.startsWith('/api/v2/health')) return new Promise<Reply>((resolve) => (finishHealth = resolve));
      if (url.startsWith('/api/v2/access')) return new Promise<Reply>((resolve) => (finishAccess = resolve));
      return undefined;
    });
    show(<SettingsPage section="status" statusView="health" />, '/settings/status');
    expect(await screen.findByRole('link', { name: 'General' })).toBeTruthy();
    // Head action keeps its place, unseen and out of reach, until Health finishes loading.
    expect(document.querySelector('.set-act')?.className).toContain('is-waiting');
    expect(document.querySelector('.set-act')?.hasAttribute('inert')).toBe(true);
    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'prompt inj' } });
    await waitFor(() => expect(finishAccess).toBeTypeOf('function'));
    expect(screen.queryByText('No settings found')).toBeNull();
    await act(async () => finishAccess(ok({ ...ACCESS, you: 'admin' })));
    expect((await screen.findByRole('link', { name: 'Screening' })).getAttribute('href')).toBe('/settings/security?open=setting:screening');
    await act(async () => finishHealth(ok({ checked: '2026-12-01T00:00:00Z', attention: 0, checks: [], stuck: [], computers: [] })));
  });
});

describe('A model sign-in @s746', () => {
  const CODE = 'WDJB-MJHT';
  const PAGE = `https://auth.example/device?user_code=${CODE}`;

  it('keeps the provider’s code and page in the dialog only, never in the query cache', async () => {
    serve((url, method) =>
      method === 'POST' && url.endsWith('/api/v2/model-subscriptions/connect')
        ? { status: 200, body: { id: 'l1', runner_id: 'r1', kind: 'codex_login', state: 'starting' } }
        : url.endsWith('/api/v2/computers/r1/logins/l1')
          ? { status: 200, body: { id: 'l1', runner_id: 'r1', state: 'waiting', url: PAGE, code: CODE, lines: [`Enter ${CODE}`] } }
          : { status: 404, body: { detail: 'not_found' } },
    );
    const kind = { connect: true, paste: true, help: '', kind: 'codex_login' as const, label: 'ChatGPT plan', owned: true, runtime: 'codex' as const, secret_label: 'auth.json' };
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [kind], subscriptions: [] }));
    show(<Providers />, '/settings/providers');
    fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /ChatGPT plan/ }));
    const dialog = await screen.findByRole('dialog', { name: 'Connect ChatGPT plan' });
    expect((await within(dialog).findByRole('link', { name: 'Open ChatGPT' })).getAttribute('href')).toBe(PAGE);
    expect(JSON.stringify(queryClient.getQueryCache().getAll().map((q) => [q.queryKey, q.state.data]))).not.toContain(CODE);
  });

  it('submits the pasted code as a form and removes it when the server accepts it', async () => {
    const waiting = { id: 'l1', runner_id: 'r1', state: 'waiting', accepts_code: true };
    let finish!: (reply: Reply) => void;
    const pending = new Promise<Reply>((resolve) => { finish = resolve; });
    let codeSent = false;
    serve((url) => {
      if (url.endsWith('/connect')) return ok(waiting);
      if (url.endsWith('/logins/l1/code')) return pending;
      if (url.endsWith('/logins/l1')) return ok({ ...waiting, code_sent: codeSent });
    });
    const kind = { connect: true, paste: true, help: '', kind: 'claude_token' as const, label: 'Claude plan', owned: true, runtime: 'claude' as const, secret_label: 'Setup token' };
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [kind], subscriptions: [] }));
    show(<Providers />, '/settings/providers');
    fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /Claude plan/ }));
    const field = await screen.findByLabelText('Code from the page');
    const form = field.closest('form')!;
    fireEvent.change(field, { target: { value: 'paste-once' } });
    fireEvent.submit(form);
    fireEvent.submit(form);
    const send = screen.getByRole<HTMLButtonElement>('button', { name: 'Send code' });
    expect(send.disabled).toBe(true);
    expect(sent.filter((r) => r.url.endsWith('/code'))).toMatchObject([{ body: { code: 'paste-once' } }]);
    codeSent = true;
    finish(ok({ ...waiting, code_sent: true }));
    await waitFor(() => expect(screen.queryByLabelText('Code from the page')).toBeNull());
  });

  it('asks for the code only after the person opens the sign-in page', async () => {
    const waiting = { id: 'l1', runner_id: 'r1', state: 'waiting', url: PAGE, accepts_code: true, computer: 'Ana Mac' };
    serve((url) => {
      if (url.endsWith('/connect')) return ok(waiting);
      if (url.endsWith('/logins/l1')) return ok(waiting);
    });
    const kind = { connect: true, paste: false, help: '', kind: 'antigravity_login' as const, label: 'Antigravity plan', owned: true, runtime: 'antigravity' as const, secret_label: 'Sign-in' };
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [kind], subscriptions: [] }));
    show(<Providers />, '/settings/providers');
    fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /Antigravity plan/ }));
    const dialog = await screen.findByRole('dialog', { name: 'Connect Antigravity plan' });
    const open = await within(dialog).findByRole('link', { name: 'Open Google' });
    expect(within(dialog).getByText('Signing in on Ana Mac')).toBeTruthy();
    expect(within(dialog).queryByLabelText('Code from the page')).toBeNull();
    fireEvent.click(open);
    expect(await within(dialog).findByLabelText('Code from the page')).toBeTruthy();
  });

  it.each([
    [ok({ id: '', kind: 'connect', runner_id: '', state: 'requested', waking: true, message: 'Installing Antigravity on Ana Mac.' }), 'Installing Antigravity on Ana Mac.'],
    [{ status: 409, body: { error: { code: 'offline', detail: 'Connect needs a computer online, on the latest Tico, with Antigravity installed' } } }, 'Connect needs a computer online, on the latest Tico, with Antigravity installed'],
  ] as const)('an Antigravity plan says why it waits and never offers Paste', async (reply, said) => {
    serve((url, method) => (method === 'POST' && url.endsWith('/connect') ? reply : undefined));
    const kind = { connect: true, paste: false, help: '', kind: 'antigravity_login' as const, label: 'Antigravity plan', owned: true, runtime: 'antigravity' as const, secret_label: 'Sign-in' };
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [kind], subscriptions: [] }));
    show(<Providers />, '/settings/providers');
    fireEvent.click(await screen.findByRole('button', { name: 'Add' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: /Antigravity plan/ }));
    const dialog = await screen.findByRole('dialog', { name: 'Connect Antigravity plan' });
    expect(await within(dialog).findByText(said)).toBeTruthy();
    expect(within(dialog).queryByRole('button', { name: 'Paste instead' })).toBeNull();
  });
});

describe('Settings › Account › API tokens', () => {
  const LIST = { tokens: [{ id: 't1', label: 'Script', created_at: '2026-11-01T00:00:00Z', last_used_at: null, revoked_at: null }], can_create: true };

  it('a new token shows once with its shell line, and is kept nowhere else @s726', async () => {
    const SECRET = 'tico_sample_secret_1234';
    serve((url, method) =>
      url.endsWith('/api/v2/me/tokens')
        ? method === 'POST'
          ? { status: 200, body: { id: 't2', token: SECRET, label: 'CI', expires_at: null } }
          : { status: 200, body: LIST }
        : { status: 200, body: { people: [] } },
    );
    show(<SettingsPage section="account" />, '/settings/account');
    fireEvent.click(await screen.findByRole('button', { name: 'Make token' }));
    const make = await screen.findByRole('dialog', { name: 'Make a token' });
    fireEvent.change(within(make).getByLabelText('Name'), { target: { value: 'CI' } });
    fireEvent.click(within(make).getByRole('button', { name: 'Make' }));
    const shown = await screen.findByRole('dialog', { name: 'Your new token' });
    expect(within(shown).getByLabelText('Token').textContent).toBe(SECRET);
    expect(within(shown).getByLabelText('Shell line').textContent).toBe(`export HUB_API_URL=${window.location.origin} HUB_TOKEN=${SECRET}`);
    expect(sent[0]).toMatchObject({ url: '/api/v2/me/tokens', method: 'POST', body: { label: 'CI' } });
    expect(JSON.stringify(queryClient.getQueryCache().getAll().map((q) => q.state.data))).not.toContain(SECRET);
  });

  it('keeps the places of the lines still being read, so Sign out stays where it is', async () => {
    const done: Array<() => void> = [];
    const late = (body: unknown) => new Promise<Reply>((resolve) => done.push(() => resolve(ok(body))));
    serve((url) => {
      if (url === '/api/humans') return late({ people: [{ id: 'me', name: 'Ana Sample', email_digest: true, notify_browser: false }] });
      if (url === '/api/v2/me/assistant') return late({ ask_first: false });
      return url.endsWith('/api/v2/me/tokens') ? ok(LIST) : undefined;
    });
    queryClient.setQueryData(['me'], { id: 'human:me', email: 'ana@example.test', role: 'person', slug: null });
    show(<Account />, '/settings/account');
    const you = await screen.findByRole('region', { name: 'You' });
    const lines = () => you.querySelectorAll('.fact').length;
    const before = lines();
    await waitFor(() => expect(done).toHaveLength(2));
    await act(async () => done.forEach((d) => d()));
    expect(await within(you).findByText('Ask before acting')).toBeTruthy();
    expect(within(you).getByText('Daily email summary')).toBeTruthy();
    expect(lines()).toBe(before);
  });

  it('Revoke asks first, and only Revoke in the question sends it @s706', async () => {
    serve((url) => (url.endsWith('/api/v2/me/tokens') ? { status: 200, body: LIST } : { status: 200, body: { people: [] } }));
    show(<SettingsPage section="account" />, '/settings/account');
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke' }));
    const ask = await screen.findByRole('alertdialog', { name: 'Revoke Script?' });
    expect(sent).toHaveLength(0);
    fireEvent.click(within(ask).getByRole('button', { name: 'Revoke' }));
    await waitFor(() => expect(sent[0]).toMatchObject({ url: '/api/v2/me/tokens/t1/revoke', method: 'POST' }));
  });

  it("an owner sees another person's token and revokes it after a confirm; Tico cannot @s706", async () => {
    const mine = { id: 'k1', label: 'Laptop', created_at: '2026-11-01T00:00:00Z', last_used_at: null, expires_at: null, revoked_at: null };
    serveFull((url) => {
      if (url === '/api/v2/me/tokens') return ok({ tokens: [mine], can_create: true });
      if (url === '/api/v2/access/tokens')
        return ok({ tokens: [mine, { ...mine, id: 'k2', label: 'Script', human: 'p2', name: 'Ben Sample', email: 'ben@example.test' }] });
      return undefined;
    });
    queryClient.setQueryData(accessQuery.queryKey, FULL);
    queryClient.setQueryData(humansQuery.queryKey, []);
    show(<Account />, '/settings/account');
    const all = await unfold("Everyone's tokens");
    expect(within(all).queryByText('Laptop')).toBeNull();
    expect(within(all).getByText('Ben Sample')).toBeTruthy();
    fireEvent.click(within(all).getByRole('button', { name: 'Revoke' }));
    fireEvent.click(within(await screen.findByRole('alertdialog', { name: 'Revoke Script?' })).getByRole('button', { name: 'Revoke' }));
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/me/tokens/k2/revoke', method: 'POST', body: {} }));
    expect(await run('settings.revokeAnyToken', { token: 'k2' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
  });

  it('a new token takes an expiry in days @s706', async () => {
    serve((url, method) => (url === '/api/v2/me/tokens' && method === 'POST' ? ok({ id: 'k3', token: 'secret-value', label: 'CI', expires_at: null }) : undefined));
    const r = await run('settings.createToken', { label: 'CI', days: 30 }, { via: 'click' });
    expect(r).toMatchObject({ ok: true });
    expect(sent).toContainEqual({ url: '/api/v2/me/tokens', method: 'POST', body: { label: 'CI', expires_in_days: 30 } });
    expect(JSON.stringify(queryClient.getQueryCache().getAll().map((q) => q.state.data))).not.toContain('secret-value');
  });
});

describe('Settings › People › the owner', () => {
  const MINE: AccessView = { ...ACCESS, people: ACCESS.people.map((p) => (p.id === 'p2' ? { ...p, sign_in: true } : p)) };
  const held = (url: string, method: string): Reply | undefined =>
    method === 'POST' ? { status: 409, body: { error: { code: 'version_conflict', detail: 'Changed' } } } : url.startsWith('/api/v2/access') ? { status: 200, body: MINE } : undefined;

  it('Make owner needs the email typed, keeps no admin unless chosen, and sends the hand-over @s753', async () => {
    serve(held);
    queryClient.setQueryData(accessQuery.queryKey, MINE);
    show(<SettingsPage section="people" open="p2" />, '/settings/people?open=p2');
    fireEvent.click(await screen.findByRole('button', { name: 'Make owner' }));
    const ask = await screen.findByRole('alertdialog', { name: 'Make Ben Sample the owner?' });
    const go = within(ask).getByRole('button', { name: 'Make owner' });
    expect(go.hasAttribute('disabled')).toBe(true);
    expect(within(ask).getByRole('checkbox', { name: 'Keep Ana Test as an admin' }).getAttribute('aria-checked')).toBe('false');
    fireEvent.change(within(ask).getByLabelText('Type ben@example.test to confirm'), { target: { value: 'ben@example.test' } });
    fireEvent.click(go);
    await waitFor(() =>
      expect(sent[0]).toMatchObject({ url: '/api/v2/access/owner', method: 'POST', body: { person: 'p2', previous_owner_bot_admin: false, confirm: true } }),
    );
    expect(await run('settings.makeOwner', { person: 'p2', keepAdmin: false }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
  });

  it('Change email needs the new address twice and sends both @s752', async () => {
    serve(held);
    queryClient.setQueryData(accessQuery.queryKey, MINE);
    show(<SettingsPage section="people" open="p1" />, '/settings/people?open=p1');
    fireEvent.click(await screen.findByRole('button', { name: 'Change email' }));
    const ask = await screen.findByRole('alertdialog', { name: 'Change your sign-in email?' });
    const go = within(ask).getByRole('button', { name: 'Change email' });
    fireEvent.change(within(ask).getByLabelText('New sign-in email'), { target: { value: 'new@example.test' } });
    expect(go.hasAttribute('disabled')).toBe(true);
    fireEvent.change(within(ask).getByLabelText('Type it again'), { target: { value: 'new@example.test' } });
    fireEvent.click(go);
    await waitFor(() =>
      expect(sent[0]).toMatchObject({
        url: '/api/v2/access/owner/email',
        method: 'POST',
        body: { email: 'new@example.test', confirm_email: 'new@example.test', confirm: true },
      }),
    );
  });

  it('Change email on a proxy session clears held writes and recent views before signing out', async () => {
    const assign = vi.fn();
    vi.stubGlobal('location', { ...window.location, assign });
    try {
      serve((url, method) => (url === '/api/v2/access/owner/email' ? ok({}) : held(url, method)));
      queryClient.setQueryData(['me'], { id: 'human:p1', email: 'maya@acme.test', role: 'owner', slug: null, proxy_session: true });
      queryClient.setQueryData(accessQuery.queryKey, MINE);
      const pending = hold(async () => 'x').catch((e: unknown) => e);
      setRecentHere('co\0human:p1', 'page:/tasks');
      noteView({ key: 'page:/inbox', to: '/inbox', trail: ['Inbox'] }, 'co\0human:p1');
      expect(recentViewsNow()).toHaveLength(1);

      show(<SettingsPage section="people" open="p1" />, '/settings/people?open=p1');
      fireEvent.click(await screen.findByRole('button', { name: 'Change email' }));
      const ask = await screen.findByRole('alertdialog', { name: 'Change your sign-in email?' });
      fireEvent.change(within(ask).getByLabelText('New sign-in email'), { target: { value: 'new@example.test' } });
      fireEvent.change(within(ask).getByLabelText('Type it again'), { target: { value: 'new@example.test' } });
      fireEvent.click(within(ask).getByRole('button', { name: 'Change email' }));

      await waitFor(() => expect(assign).toHaveBeenCalledWith('/api/v2/logout'));
      expect(await pending).toBeInstanceOf(Error);
      expect(heldCount()).toBe(0);
      expect(recentViewsNow()).toEqual([]);
    } finally {
      clearHeld();
      localStorage.clear();
      vi.unstubAllGlobals();
    }
  });
});

describe('Settings › Computers › when idle', () => {
  it('the computers-sleep switch sends at once @s705', async () => {
    serve((url) => (url === '/api/v2/operations' ? ok({ computers: [] }) : { status: 404, body: { detail: 'not_found' } }));
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    queryClient.setQueryData(sleepQuery.queryKey, {
      ...{ active: false, blocker: '', idle_since: null, last_error: '', last_request: null, layout: null, minutes: 120, source: 'owner', wake_at: null },
      ...{ hosted: true, managed: false, hours: 2, runners: false },
    } as const);
    show(<SettingsPage section="computers" />, '/settings/computers', () => loadSection(queryClient, 'computers'));
    const sw = await screen.findByRole('switch', { name: "Agents' computers sleep too" });
    fireEvent.click(sw);
    await waitFor(() => expect(sent[0]).toMatchObject({ url: '/api/v2/sleep', method: 'POST', body: { runners: true } }));
  });
});

describe('Settings › Providers › a subscription', () => {
  it('Rename saves the name without changing ownership @s747', async () => {
    serve((url, method) => (method === 'POST' ? { status: 200, body: {} } : url.startsWith('/api/v2/access') ? { status: 200, body: ACCESS } : { status: 404, body: { detail: 'not_found' } }));
    const kind = { connect: true, help: '', kind: 'claude_login' as const, label: 'Claude', owned: true, paste: false, runtime: 'claude' as const, secret_label: '' };
    const plan = listedPlan({ id: 's1', kind: 'claude_login', name: 'Plan One', label: 'Claude', preview: 'ben@acme.test', owner_id: 'human:p2', owner_name: 'Ben Sample' });
    queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [kind], subscriptions: [plan] }));
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    show(<Providers open="s1" />, '/settings/providers?open=s1');
    fireEvent.click(await screen.findByRole('button', { name: 'More for ben@acme.test' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Rename' }));
    const edit = await screen.findByRole('dialog', { name: 'Rename ben@acme.test' });
    expect(within(edit).queryByRole('combobox', { name: 'Held by' })).toBeNull();
    const field = within(edit).getByLabelText('Name');
    const save = within(edit).getByRole<HTMLButtonElement>('button', { name: 'Save' });
    const name = `${'🌿'.repeat(66)}'s Claude plan`;
    fireEvent.change(field, { target: { value: `${name}🌿` } });
    expect(save.disabled).toBe(true);
    expect(await run('settings.editSubscription', { subscription: 's1', name: `${name}🌿` }, { via: 'click' })).toMatchObject({ ok: false });
    expect(sent).toEqual([]);
    fireEvent.change(field, { target: { value: ` ${name} ` } });
    expect(save.disabled).toBe(false);
    fireEvent.click(save);
    await waitFor(() => expect(sent[0]).toMatchObject({ url: '/api/v2/model-subscriptions/s1', method: 'POST', body: { name } }));
    expect((sent[0]?.body as Record<string, unknown>).owner_id).toBeUndefined();
  });
});

describe('Settings › Security', () => {
  it('a detector switch sends at once; Tico may turn one on but not off, nor open Tico support @s1079', async () => {
    serve();
    const modes = { document: 'hold', slack: 'hold', watcher: 'hold', webhook: 'hold', mail: 'warn' } as const;
    queryClient.setQueryData(screeningQuery.queryKey, { modes, defaults: modes, layers: { patterns: true, model: true }, model: true, sources: [], recent: [] });
    show(<SettingsPage section="security" />, '/settings/security');
    fireEvent.click(await screen.findByRole('switch', { name: 'Patterns' }));
    await waitFor(() => expect(sent[0]).toMatchObject({ url: '/api/v2/screening', method: 'PUT', body: { patterns: false } }));
    expect(await run('settings.setDetector', { detector: 'model', on: false }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('settings.setScreening', { door: 'webhook', mode: 'off' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('settings.setSupport', { on: true }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toHaveLength(1);
  });

  it('When caught sets every door but mail, which has its own row @s1079', async () => {
    const SCREEN = { modes: { webhook: 'warn', watcher: 'warn', mail: 'warn' }, layers: { patterns: true, model: true }, sources: [] };
    serve(() => ({ status: 200, body: SCREEN }));
    queryClient.setQueryData(screeningQuery.queryKey, SCREEN as never);
    show(<SettingsPage section="security" />, '/settings/security');
    fireEvent.click(within(await screen.findByRole('group', { name: 'When caught' })).getByRole('button', { name: 'Hold' }));
    await waitFor(() => expect(sent.map((x) => x.body)).toEqual([{ webhook: 'hold' }, { watcher: 'hold' }]));
    expect(within(screen.getByRole('group', { name: 'In mail' })).queryByRole('button', { name: 'Hold' })).toBeNull();
  });

  const security = () => {
    queryClient.setQueryData(accessQuery.queryKey, FULL);
    queryClient.setQueryData(screeningQuery.queryKey, {
      modes: { webhook: 'warn' },
      layers: { patterns: true, model: true },
      sources: [{ id: 'webhook', name: 'Webhooks' }],
      recent: [{ at: '2026-11-18T10:00:00Z', action: 'held', source: 'webhook', score: 0.91, task: 't9' }],
    } as never);
    serveFull((url, method) => {
      if (url === '/api/v2/support/access' && method === 'GET')
        return ok({ available: true, active: null, last: null, sessions: [], can_start: true, can_full: true });
      if (url === '/api/v2/support/tickets') return ok({ tickets: [{ id: 't1', status: 'open', created_at: '2026-11-18T09:00:00Z' }] });
      if (url.startsWith('/api/v2/support')) return ok({ available: false });
      return undefined;
    });
    show(<Security />, '/settings/security');
  };

  it('lets Tico support in against the open request; letting in is closed to Tico, Stop is open @s1124', async () => {
    security();
    const support = await screen.findByRole('region', { name: 'Tico support' });
    fireEvent.click(await within(support).findByRole('switch', { name: 'Tico support may sign in' }));
    const dlg = await screen.findByRole('alertdialog', { name: 'Let Tico support sign in?' });
    fireEvent.click(await within(dlg).findByRole('button', { name: 'Let in' }));
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/support/access', method: 'POST', body: { ticket_id: 't1', tier: 'app', hours: 72 } }));
    expect(await run('settings.letSupportIn', { ticket: 't1', tier: 'full', hours: 1 }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('settings.stopSupport', { session: 's1' }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent).toContainEqual({ url: '/api/v2/support/access/s1/stop', method: 'POST', body: {} });
  });
});

describe('Settings › Providers @s710', () => {
  const planId = '5ed13d77-db89-42a3-90a6-cd51a8d977f0';
  it.each([
    ['models', 's1', 'providers', false],
    ['agents', planId, 'providers', true],
    ['agents', '5ed13d77-db89-42a3-90a6-cd51a8d977f2', 'agents', true],
  ])('routes the %s bookmark for %s to %s with a cached list %s', async (section, open, expected, cached) => {
    if (cached) queryClient.setQueryData(subscriptionsQuery.queryKey, plansList({ kinds: [], subscriptions: [] }));
    serve((url) => url === '/api/v2/model-subscriptions' ? ok({ kinds: [], subscriptions: [{ id: planId }, { id: '5ed13d77db8942a390a6cd51a8d977f1' }] }) : undefined);
    const root = createRootRoute();
    const beforeLoad = settingsRoute.options.beforeLoad!;
    const route = createRoute({
      getParentRoute: () => root,
      path: '/settings/$section',
      validateSearch: settingsRoute.options.validateSearch,
      beforeLoad: (ctx) => beforeLoad({
        ...ctx,
        context: { queryClient },
      }),
      component: () => <div>Loaded settings</div>,
    });
    const router = createRouter({ routeTree: root.addChildren([route]), history: createMemoryHistory({ initialEntries: [`/settings/${section}?open=${open}`] }) });
    render(<RouterProvider router={router} />);
    await screen.findByText('Loaded settings');
    expect(router.state.location.pathname).toBe(`/settings/${expected}`);
    expect(router.state.location.search).toEqual({ open });
    if (cached) expect(read).toEqual(['/api/v2/model-subscriptions']);
  });
});

describe('Settings › History @s1080', () => {
  it('History is one list; People and Agents narrow it in the address', async () => {
    serve();
    queryClient.setQueryData(historyQuery.queryKey, {
      items: [
        { id: 'h1', at: '2026-11-18T10:00:00Z', actor: 'human:p2', kind: 'task', subject: 'Plan the launch', result: 'Done' },
        { id: 'h2', at: '2026-11-18T09:00:00Z', actor: 'bot:builder', kind: 'run', subject: 'Built it', result: '' },
      ],
      names: { 'human:p2': 'Ben Sample', 'bot:builder': 'Builder' },
    });
    const router = show(<SettingsPage section="status" statusView="history" who="people" />, '/settings/status?view=history&who=people');
    expect(await screen.findByTitle('Ben Sample, Plan the launch: Done')).toBeTruthy();
    expect(screen.queryByTitle('Builder, Built it')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Agents' }));
    await waitFor(() => expect(router.state.location.search).toEqual({ view: 'history', who: 'agents' }));
  });

  it('reads the next page by its cursor when the list reaches its end', async () => {
    serve((url) => (url.includes('before=c1') ? ok({ items: [{ id: 'h0', at: '2026-11-01T09:00:00Z', actor: 'human:p1', kind: 'task', subject: 'Older work' }], names: { 'human:p1': 'Ana Sample' }, next: null }) : undefined));
    queryClient.setQueryData(historyQuery.queryKey, { items: [{ id: 'h1', at: '2026-11-18T09:00:00Z', actor: 'human:p1', kind: 'task', subject: 'New work', result: '' }], names: { 'human:p1': 'Ana Sample' }, next: 'c1' } as never);
    show(<SettingsPage section="status" statusView="history" />, '/settings/status?view=history');
    fireEvent.click(await screen.findByRole('button', { name: 'End' }));
    expect(await screen.findByTitle('Ana Sample, Older work')).toBeTruthy();
    expect(screen.getByTitle('Ana Sample, New work')).toBeTruthy();
    expect(read.filter((u) => u.includes('before=')).length).toBe(1);
  });

  it('keeps older matches reachable after a filtered page is empty and the next read fails', async () => {
    let attempts = 0;
    serve((url) => {
      if (!url.includes('before=c1')) return undefined;
      if (++attempts === 1) return { status: 422, body: { error: { code: 'timeout', detail: 'History stopped' } } };
      return ok({ items: [{ id: 'h0', at: '2026-11-01T09:00:00Z', actor: 'human:p2', kind: 'task', subject: 'Older work' }], names: { 'human:p2': 'Ben Sample' } });
    });
    queryClient.setQueryData(historyQuery.queryKey, {
      items: [{ id: 'h1', at: '2026-11-18T09:00:00Z', actor: 'bot:builder', kind: 'run', result: 'Done' }],
      names: { 'bot:builder': 'Builder' },
      next: 'c1',
    });
    show(<SettingsPage section="status" statusView="history" who="people" />, '/settings/status?view=history&who=people');
    fireEvent.click(await screen.findByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    expect(await screen.findByTitle('Ben Sample, Older work')).toBeTruthy();
    expect(attempts).toBe(2);
  });
});

describe('Settings: a part drawn above others is read before they show', () => {
  const PLANS = { kinds: [], subscriptions: [] };
  const providers = (answer: () => Promise<Reply>) =>
    serve((url) => (url === '/api/v2/model-subscriptions' ? ok(PLANS) : url === '/api/v2/providers' ? answer() : undefined));

  it('Providers waits for what runs Decide', async () => {
    let finish!: (reply: Reply) => void;
    providers(() => new Promise<Reply>((resolve) => (finish = resolve)));
    show(<SettingsPage section="providers" />, '/settings/providers');
    await waitFor(() => expect(finish).toBeTruthy());
    await waitFor(() => expect(queryClient.getQueryData(subscriptionsQuery.queryKey)).toBeTruthy());
    expect(screen.queryByRole('region', { name: 'Your pool' })).toBeNull();
    await act(async () => finish(ok({ decide: { label: 'Tico Agent Tools' } })));
    expect(await screen.findByRole('region', { name: 'Decide' })).toBeTruthy();
    expect(screen.getByRole('region', { name: 'Your pool' })).toBeTruthy();
  });

  it('a read that fails holds nothing back', async () => {
    providers(async () => ({ status: 500, body: {} }));
    show(<SettingsPage section="providers" />, '/settings/providers');
    expect(await screen.findByRole('region', { name: 'Your pool' })).toBeTruthy();
  });
});

describe('Settings › General @s1072', () => {
  const SETUP = {
    names: { company_name: '', app_name: 'Tico', assistant_name: 'Helper', owner_name: 'Ana Setup', team_domain: 'example.test', website: 'https://example.test' },
    answers: { building: 'Garden kits', what_we_do: 'We sell kits', customers: 'consumers', regions: ['Oregon'], teams_off: ['Growth'], first_job: 'grow' },
    selected: { helper: { template: 'assistant', display_name: 'Helper', instructions: 'Be brief', reports_to: '' } },
    completed: '2026-01-01T00:00:00Z',
    bots: [],
    needed: false,
  };
  const repo = (full_name: string, enabled: boolean) => ({ full_name, enabled, reachable: true, default_branch: 'main', bot_repo: false, last_seen_at: null, setup_command: null, setup_source: null });
  const REPOS = { github_connected: true, github_installed: true, new_bot_default: 'own', repositories: [repo('acme/web', true), repo('acme/api', false)] };
  /** The name's only route is the whole setup record (PUT /api/v2/setup): it is read and sent back with only the name changed.
      GET /api/v2/config reads the saved name (config is read again after a write). */
  const general = (putStatus = 200, repos: unknown = { github_connected: false, github_installed: false, new_bot_default: 'own', repositories: [] }) => {
    let name = CONFIG.company_name;
    serve((url, method) => {
      if (url === '/api/v2/config' && method === 'GET') return ok({ ...CONFIG, company_name: name });
      if (url === '/api/v2/setup' && method === 'GET') return ok(SETUP);
      if (url === '/api/v2/setup' && method === 'PUT') {
        if (putStatus !== 200) return { status: putStatus, body: { error: { code: 'forbidden', detail: 'Only the owner may set this company up' } } };
        name = (sent.at(-1)?.body as { names: { company_name: string } }).names.company_name;
        return ok(SETUP);
      }
      if (url.startsWith('/api/v2/repositories')) return ok(repos);
      if (url === '/api/v2/system/storage') return ok({ active: null, server: { mode: 'disk' }, tico: null, copy: { done: 0, total: 0 }, earlier: [] });
      return undefined;
    });
    show(<General />, '/settings/general');
  };
  const companyName = () => (queryClient.getQueryData(['config']) as { company_name: string }).company_name;
  beforeEach(() => queryClient.setQueryData(accessQuery.queryKey, ACCESS));

  it('does not move the version controls when the company link arrives late', async () => {
    let finish!: (reply: Reply) => void;
    serve((url) => {
      if (url === '/api/v2/company/server-connection') return new Promise<Reply>((resolve) => (finish = resolve));
      if (url.startsWith('/api/v2/repositories')) return ok(REPOS);
      if (url.startsWith('/api/v2/access')) return ok(ACCESS);
      return undefined;
    });
    show(<General />, '/settings/general');
    expect(await screen.findByRole('region', { name: 'Repositories' })).toBeTruthy();
    const version = screen.getByRole('region', { name: 'Tico' });
    await act(async () => finish(ok({ company: null })));
    const company = await screen.findByRole('region', { name: 'Tico company' });
    expect(version.compareDocumentPosition(company) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('draws Privacy without waiting for the company link, which lands below it', async () => {
    let finish!: (reply: Reply) => void;
    serve((url) => {
      if (url === '/api/v2/company/server-connection') return new Promise<Reply>((resolve) => (finish = resolve));
      if (url.startsWith('/api/v2/repositories')) return ok(REPOS);
      if (url.startsWith('/api/v2/access')) return ok(ACCESS);
      if (url === '/api/v2/system/usage-count') return ok({ enabled: true, notice: true });
      return undefined;
    });
    show(<General />, '/settings/general');
    const privacy = await screen.findByRole('region', { name: 'Privacy' });
    await waitFor(() => expect(finish).toBeTruthy());
    expect(screen.queryByRole('region', { name: 'Tico company' })).toBeNull();
    await act(async () => finish(ok({ company: null })));
    const company = await screen.findByRole('region', { name: 'Tico company' });
    expect(privacy.compareDocumentPosition(company) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('gives the page owner picker only to whoever the server lets change it @4857-S10', async () => {
    const pages = { finance: { bot: 'bot:fo', name: 'Finance', choice: 'bot:fo', default: 'bot:fo' } };
    queryClient.setQueryData(['settings', 'page-owners'], { pages, canChange: false });
    general();
    expect(await screen.findByRole('region', { name: 'Page owners' })).toBeTruthy();
    expect(screen.queryByRole('combobox', { name: 'Finance owner' })).toBeNull();
    act(() => {
      queryClient.setQueryData(['settings', 'page-owners'], { pages, canChange: true });
    });
    expect(await screen.findByRole('combobox', { name: 'Finance owner' })).toBeTruthy();
  });

  it('the owner renames the company in place; only the name changes in the setup sent back', async () => {
    general();
    fireEvent.click(await screen.findByRole('button', { name: 'Company name, Sample Co' }));
    const box = screen.getByRole('textbox', { name: 'Company name' });
    fireEvent.change(box, { target: { value: '  Renamed Co ' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    // Shown at once, before the server answers.
    expect(await screen.findByRole('button', { name: 'Company name, Renamed Co' })).toBeTruthy();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({
      url: '/api/v2/setup',
      method: 'PUT',
      body: {
        // owner_name blank: a name there would rename the owner on the roster; blank leaves the roster as it is.
        names: { ...SETUP.names, company_name: 'Renamed Co', owner_name: '' },
        answers: SETUP.answers,
        selected: SETUP.selected,
      },
    });
    // Config is read again once the server has taken the name; the read, once answered, keeps it.
    await waitFor(() => expect(read).toContain('/api/v2/config'));
    await waitFor(() => expect(queryClient.getQueryState(['config'])).toMatchObject({ fetchStatus: 'idle', status: 'success' }));
    expect(companyName()).toBe('Renamed Co');
  });

  it('leaving the field saves; Escape and an unchanged name send nothing', async () => {
    general();
    fireEvent.click(await screen.findByRole('button', { name: 'Company name, Sample Co' }));
    fireEvent.keyDown(screen.getByRole('textbox', { name: 'Company name' }), { key: 'Escape' });
    fireEvent.click(await screen.findByRole('button', { name: 'Company name, Sample Co' }));
    fireEvent.blur(screen.getByRole('textbox', { name: 'Company name' }));
    expect(sent).toEqual([]);
    fireEvent.click(await screen.findByRole('button', { name: 'Company name, Sample Co' }));
    const box = screen.getByRole('textbox', { name: 'Company name' });
    fireEvent.change(box, { target: { value: 'Blur Co' } });
    fireEvent.blur(box);
    await waitFor(() => expect(sent).toHaveLength(1));
    expect((sent[0]?.body as { names: { company_name: string } }).names.company_name).toBe('Blur Co');
  });

  it('a refusal takes the name back and says so', async () => {
    general(403);
    fireEvent.click(await screen.findByRole('button', { name: 'Company name, Sample Co' }));
    const box = screen.getByRole('textbox', { name: 'Company name' });
    fireEvent.change(box, { target: { value: 'Nope Co' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    expect(await screen.findByText(/Couldn't save/)).toBeTruthy();
    expect(companyName()).toBe('Sample Co');
  });

  it('an admin reads the name; Tico may rename (ordinary work)', async () => {
    queryClient.setQueryData(accessQuery.queryKey, { ...ACCESS, you: 'admin' });
    general();
    expect(await screen.findByText('Sample Co')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Company name/ })).toBeNull();
    expect(await run('settings.renameCompany', { name: 'Tico Co' }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent.map((x) => x.method + ' ' + x.url)).toEqual(['PUT /api/v2/setup']);
  });

  it('shows the icon and the Repositories card; Add goes through an action', async () => {
    general(200, REPOS);
    expect(await screen.findByRole('img', { name: 'Team icon' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Change' })).toBeTruthy();
    expect(within(await screen.findByRole('region', { name: 'Repositories' })).getByText('acme/web')).toBeTruthy();
    const off = await unfold('Not in use');
    fireEvent.click(within(off).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/repositories/acme/api', method: 'PUT', body: { enabled: true } }));
  });

  it('Health\'s "Choose a repository" lands on Repositories with Not in use open; one Add and Health reads Fine', async () => {
    let inUse = false;
    const look = { id: 'github', label: 'GitHub', status: 'warn', summary: 'Connected to Acme, but no repository is in use, so the Builder has nowhere to write.', fixes: [{ label: 'Choose a repository', href: '#/settings/general/set-repos' }] };
    const fine = { id: 'github', label: 'GitHub', status: 'ok', summary: 'Connected to Acme.', fixes: [] };
    serve((url, method) => {
      if (url === '/api/v2/health') return ok({ checked: new Date().toISOString(), checks: [inUse ? fine : look] });
      if (url === '/api/v2/setup') return ok(SETUP);
      if (url === '/api/v2/repositories/acme/web' && method === 'PUT') {
        inUse = true;
        return ok({});
      }
      if (url.startsWith('/api/v2/repositories')) return ok({ ...REPOS, repositories: [repo('acme/web', inUse), repo('acme/api', false)] });
      if (url === '/api/v2/system/storage') return ok({ active: null, server: { mode: 'disk' }, tico: null, copy: { done: 0, total: 0 }, earlier: [] });
      return undefined;
    });
    const root = createRootRoute({
      component: () => (
        <>
          <ActionsRoot dot={() => null} fold={() => {}} />
          <Outlet />
        </>
      ),
    });
    const page = createRoute({
      getParentRoute: () => root,
      path: '/settings/$section',
      validateSearch: settingsRoute.options.validateSearch,
      component: function Page() {
        const { section } = page.useParams();
        const { open } = page.useSearch();
        return <SettingsPage key={section} section={section as 'general' | 'status'} open={open} />;
      },
    });
    const router = createRouter({ routeTree: root.addChildren([page]), history: createMemoryHistory({ initialEntries: ['/settings/status'] }) });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    const github = await screen.findByTitle('GitHub');
    expect(within(github).getByText('Look')).toBeTruthy();
    // The kit's link is a plain anchor in tests (main.tsx hands it the router's): follow its address the same way.
    const href = within(github).getByRole('link', { name: 'Choose a repository' }).getAttribute('href') ?? '';
    expect(href).toBe('/settings/general?open=setting:repositories');
    await act(() => router.navigate({ href }));
    const off = (await screen.findByText('acme/api')).closest<HTMLElement>('section, [role="region"]') as HTMLElement;
    expect(router.state.location.pathname).toBe('/settings/general');
    // Landed on the Repositories card, not the top of General.
    await waitFor(() => expect(document.activeElement?.closest('[data-target="setting:repositories"]')).toBeTruthy());
    expect(within(off).getAllByRole('button', { name: 'Add' })).toHaveLength(2);
    fireEvent.click(within(off).getAllByRole('button', { name: 'Add' })[1] as HTMLElement);
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/repositories/acme/web', method: 'PUT', body: { enabled: true } }));
    await act(() => router.navigate({ to: '/settings/$section', params: { section: 'status' } }));
    fireEvent.click(await screen.findByRole('button', { name: 'Check now' }));
    expect(await screen.findByText('Connected to Acme.')).toBeTruthy();
    expect(within(screen.getByTitle('GitHub')).getByText('Fine')).toBeTruthy();
    // Nav combines Health/Monitor/History into Status, drops Contacts, and keeps Changelog.
    expect(screen.getByRole('link', { name: 'Status' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Changelog' })).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Contacts' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Monitor' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'Health' })).toBeNull();
    expect(screen.queryByRole('link', { name: 'History' })).toBeNull();
  });

  it('Tico may not change the icon or make a repository', async () => {
    serve();
    const file = new File(['x'], 'icon.png', { type: 'image/png' });
    expect(await run('settings.teamIcon', { file }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('settings.createRepo', { name: 'site' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toEqual([]);
  });
});

describe('Settings › People: joining, left and adds @s1073', () => {
  beforeEach(() => queryClient.setQueryData(accessQuery.queryKey, FULL));

  it('adds a person, and restores someone who left', async () => {
    serveFull((url, method) => url === '/api/v2/access/humans' && method === 'POST' ? ok({ person: 'p9' }) : undefined);
    show(
      <>
        <AddPersonButton />
        <People />
      </>,
      '/settings/people',
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Add person' }));
    const dlg = await screen.findByRole('dialog', { name: 'Add a person' });
    fireEvent.change(within(dlg).getByRole('textbox', { name: 'Email' }), { target: { value: 'dee@example.test' } });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Invite' }));
    expect(await screen.findByText('Invite sent')).toBeTruthy();
    expect(sent).toContainEqual({ url: '/api/v2/access/humans', method: 'POST', body: { email: 'dee@example.test', name: '' } });
    expect(sent).toContainEqual({ url: '/api/v2/access/humans/p9/invite', method: 'POST', body: {} });
    const left = await unfold('Left');
    fireEvent.click(within(left).getByRole('button', { name: 'Restore' }));
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/access/humans/p3', method: 'POST', body: { left: false } }));
  });

  it('says the invite was not sent when the person is added but the invite fails', async () => {
    serveFull((url, method) =>
      url === '/api/v2/access/humans' && method === 'POST'
        ? ok({ person: 'p9' })
        : url === '/api/v2/access/humans/p9/invite'
          ? { status: 422, body: { error: { code: 'invite_failed', detail: "Tico's sign-in service couldn't be reached, so the invite wasn't sent." } } }
          : undefined,
    );
    show(<AddPersonButton />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Add person' }));
    const dlg = await screen.findByRole('dialog', { name: 'Add a person' });
    fireEvent.change(within(dlg).getByRole('textbox', { name: 'Email' }), { target: { value: 'dee@example.test' } });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Invite' }));
    const told = screen.getByRole('region', { name: 'Notifications' });
    await waitFor(() => expect(told.textContent).toContain("Added, but the invite was not sent: Tico's sign-in service couldn't be reached"));
    expect(told.textContent).not.toContain('Invite sent');
  });

  it('adds a person without attempting an invite when invite email is disabled', async () => {
    const view = { ...FULL, invite_email: false };
    queryClient.setQueryData(accessQuery.queryKey, view);
    serve((url, method) => {
      if (url === '/api/v2/access') return ok(view);
      if (url === '/api/v2/access/humans' && method === 'POST') return ok({ person: 'p9' });
      if (url === '/api/v2/access/humans/p9/invite')
        return { status: 422, body: { error: { code: 'invite_unavailable', detail: 'Invite email is disabled.' } } };
    });
    show(<AddPersonButton />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Add person' }));
    const dlg = await screen.findByRole('dialog', { name: 'Add a person' });
    fireEvent.change(within(dlg).getByRole('textbox', { name: 'Email' }), { target: { value: 'dee@example.test' } });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Add' }));
    const told = screen.getByRole('region', { name: 'Notifications' });
    expect(await within(told).findByText('Added')).toBeTruthy();
    expect(sent).toEqual([{ url: '/api/v2/access/humans', method: 'POST', body: { email: 'dee@example.test', name: '' } }]);
  });

  it('offers Send invite on the row of an added person who may sign in', async () => {
    const added = { id: 'p4', name: 'Dee New', email: 'dee@example.test', left: false, owner: false, role: 'member', sign_in: true, can_sign_in: true };
    const view = { ...FULL, people: [...FULL.people, added] };
    queryClient.setQueryData(accessQuery.queryKey, view);
    serve((url) => (url === '/api/v2/access' ? ok(view) : undefined));
    show(<People open="p4" />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Send invite' }));
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/access/humans/p4/invite', method: 'POST', body: {} }));
  });

  const NOTHING = { person: { id: 'p2', name: 'Ben Sample' }, plans: [], bots: [], reports: [], to: null, tasks: 0, asks: 0, message_bot: null, groups: [] };
  const bot = (slug: string, name: string) => ({ id: `id-${slug}`, slug, name });

  it('Remove names the plan and the bots that lose their model first, and Cancel changes nothing', async () => {
    const seen = {
      ...NOTHING,
      plans: [{ id: 's1', name: 'Company Max', kind: 'Claude', bots: [bot('builder', 'Builder'), bot('support', 'Support')] }],
      bots: [bot('builder', 'Builder'), bot('support', 'Support')],
      reports: [{ id: 'p4', name: 'Sam' }],
      to: { id: 'p1', name: 'Ana Test' },
    };
    serveFull((url) => (url === '/api/v2/humans/p2/leaving' ? ok(seen) : undefined));
    show(<People open="p2" />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    const dlg = await screen.findByRole('alertdialog', { name: 'Remove Ben Sample?' });
    const press = await within(dlg).findByRole('button', { name: "Remove, and stop 2 agents' model" });
    expect(within(dlg).getByRole('link', { name: 'Builder' })).toBeTruthy();
    expect(within(dlg).getByTestId('leaving').textContent).toContain('Ana Test');
    fireEvent.click(within(dlg).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(press.isConnected).toBe(false));
    expect(sent).toEqual([]);
  });

  it('someone with nothing to move gets the plain dialog and a plain Remove', async () => {
    serveFull((url) => (url === '/api/v2/humans/p2/leaving' ? ok(NOTHING) : undefined));
    show(<People open="p2" />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    const dlg = await screen.findByRole('alertdialog', { name: 'Remove Ben Sample?' });
    await waitFor(() => expect(read).toContain('/api/v2/humans/p2/leaving'));
    await waitFor(() => expect((within(dlg).getByRole('button', { name: 'Remove' }) as HTMLButtonElement).disabled).toBe(false));
    expect(within(dlg).queryByTestId('leaving')).toBeNull();
    fireEvent.click(within(dlg).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/humans/p2', method: 'POST', body: { left: true } }));
  });

  it('Remove stays off until the list loads; a failed list says so and Try again reads it again', async () => {
    let calls = 0;
    serveFull((url) => {
      if (url !== '/api/v2/humans/p2/leaving') return undefined;
      calls += 1;
      return calls === 1 ? { status: 403, body: { code: 'forbidden', message: 'No' } } : ok(NOTHING);
    });
    show(<People open="p2" />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    const dlg = await screen.findByRole('alertdialog', { name: 'Remove Ben Sample?' });
    expect(await within(dlg).findByTestId('leaving-error')).toBeTruthy();
    const press = within(dlg).getByRole('button', { name: 'Remove' }) as HTMLButtonElement;
    expect(press.disabled).toBe(true);
    fireEvent.click(press);
    fireEvent.click(within(dlg).getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect((within(dlg).getByRole('button', { name: 'Remove' }) as HTMLButtonElement).disabled).toBe(false));
    expect(within(dlg).queryByTestId('leaving-error')).toBeNull();
    expect(calls).toBe(2);
    expect(sent).toEqual([]);
  });

  it('reopened, Remove shows nothing from the last list and stays off until the fresh one loads', async () => {
    const before = { ...NOTHING, plans: [{ id: 's1', name: 'Company Max', kind: 'Claude', bots: [bot('builder', 'Builder')] }], bots: [bot('builder', 'Builder')] };
    let calls = 0;
    let answer: (r: Reply) => void = () => {};
    serve((url) => {
      if (url === '/api/v2/access') return ok(FULL);
      if (url !== '/api/v2/humans/p2/leaving') return undefined;
      calls += 1;
      return calls === 1 ? ok(before) : new Promise<Reply>((done) => (answer = done));
    });
    show(<People open="p2" />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    let dlg = await screen.findByRole('alertdialog', { name: 'Remove Ben Sample?' });
    await within(dlg).findByRole('button', { name: "Remove, and stop 1 agent's model" });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    dlg = await screen.findByRole('alertdialog', { name: 'Remove Ben Sample?' });
    await waitFor(() => expect(calls).toBe(2));
    // The plan was disconnected since: the old list must not stand in for the new one.
    expect(within(dlg).queryByTestId('leaving')).toBeNull();
    const press = within(dlg).getByRole('button', { name: 'Remove' }) as HTMLButtonElement;
    expect(press.disabled).toBe(true);
    answer(ok(NOTHING));
    await waitFor(() => expect((within(dlg).getByRole('button', { name: 'Remove' }) as HTMLButtonElement).disabled).toBe(false));
    expect(within(dlg).queryByTestId('leaving')).toBeNull();
    expect(sent).toEqual([]);
  });

  it('Restore says which plan went and which bots to set to it again', async () => {
    const restored = {
      name: 'Cal Former',
      reports: [{ id: 'p4', name: 'Sam' }],
      plans: [
        { name: 'Company Max', kind: 'Claude', bots: [bot('builder', 'Builder')] },
        { name: 'Cal Codex', kind: 'Codex', bots: [bot('support', 'Support')] },
      ],
      bots: [bot('builder', 'Builder'), bot('support', 'Support')],
    };
    serveFull((url, method) => (url === '/api/v2/access/humans/p3' && method === 'POST' ? ok({ person: 'p3', restored }) : undefined));
    show(<People />, '/settings/people');
    const left = await unfold('Left');
    fireEvent.click(within(left).getByRole('button', { name: 'Restore' }));
    const said = (await screen.findByText(/Cal Former is back\./)).textContent ?? '';
    // Each plan names only its own bots.
    expect(said).toMatch(/Company Max was removed: [^.]*then set Builder to it\. Their Cal Codex was removed: [^.]*then set Support to it\./);
  });

  it('widening who can join, raising the limit and restoring are closed to Tico; tightening is open', async () => {
    serve();
    expect(await run('settings.setJoining', { allowed: FULL.allowed, domains: ['other.test', 'example.test'] }, { via: 'tico' })).toMatchObject({
      ok: false,
      error: 'not_allowed',
    });
    expect(await run('settings.agentLimit', { limit: 5 }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('settings.restorePerson', { person: 'p3' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toEqual([]);
    expect(await run('settings.setJoining', { allowed: [], domains: [] }, { via: 'tico' })).toMatchObject({ ok: true });
    expect(sent[0]).toMatchObject({ url: '/api/v2/access/allow', method: 'PUT', body: { allowed: [], allowed_domains: [] } });
  });
});

describe('Settings › Contacts @s1078', () => {
  it('lists the types with their counts; an opened type shows its fields and Add field sends one', async () => {
    serve();
    queryClient.setQueryData(contactTypesQuery.queryKey, [
      { key: 'organization', name: 'Organization', built_in: true, count: 1200, approximate: true },
      { key: 'person', name: 'Person', built_in: true, count: 3, approximate: false },
    ]);
    queryClient.setQueryData(contactTypeQuery('organization').queryKey, {
      attributes: [{ key: 'domain', name: 'Domain', value_type: 'domain', owner: 'tico', required: false }],
    });
    show(<ContactFields initial="organization" />, '/library/contacts');
    const person = await screen.findByTitle('Person');
    expect(within(person).getByText('3')).toBeTruthy();
    expect(within(screen.getByTitle('Organization')).getByText('1,200+')).toBeTruthy();
    const fields = await screen.findByRole('region', { name: /Organization fields/ });
    expect(within(fields).getByTitle('Domain')).toBeTruthy();
    fireEvent.click(within(fields).getByRole('button', { name: 'Add field' }));
    const dlg = await screen.findByRole('dialog', { name: 'Add a field to Organization' });
    fireEvent.change(within(dlg).getByLabelText('Name'), { target: { value: 'Ships to' } });
    fireEvent.change(within(dlg).getByLabelText('What it holds'), { target: { value: 'Where orders go' } });
    fireEvent.click(within(dlg).getByRole('button', { name: 'Add' }));
    await waitFor(() =>
      expect(sent.at(-1)).toMatchObject({
        url: '/api/v2/entities/types/organization/attributes',
        method: 'POST',
        body: { key: 'ships_to', name: 'Ships to', value_type: 'text', description: 'Where orders go' },
      }),
    );
  });
});

describe('Search settings @s1130', () => {
  it('arrow keys move through what the words find, sections and settings', async () => {
    serve((url) => url === '/api/employees' ? ok([]) : undefined);
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    show(<SettingsPage section="general" />, '/settings/general');
    const box = await screen.findByRole('textbox', { name: 'Search settings' });
    fireEvent.change(box, { target: { value: 'computers' } });
    const found = async () => within(await screen.findByRole('region', { name: 'Results' })).getAllByRole('link');
    expect((await found()).map((l) => l.getAttribute('href'))).toEqual(['/settings/computers']);
    fireEvent.change(box, { target: { value: 'mo' } });
    const links = await found();
    expect(links.map((l) => l.textContent)).toEqual(['Motion', 'Modules', 'Monitor', 'Default models', 'Providers', 'Appearance']);
    fireEvent.keyDown(box, { key: 'ArrowDown' });
    expect(links[0]!.getAttribute('aria-current')).toBe('true');
    fireEvent.keyDown(box, { key: 'ArrowDown' });
    expect(links[1]!.getAttribute('aria-current')).toBe('true');
    expect(links[0]!.getAttribute('aria-current')).toBeNull();
    fireEvent.keyDown(box, { key: 'ArrowUp' });
    fireEvent.keyDown(box, { key: 'ArrowUp' });
    expect(links.at(-1)!.getAttribute('aria-current')).toBe('true');
  });

  const records = [
    { query: 'add people', name: 'Can add people', kind: 'people', url: '/api/v2/access', empty: { ...FULL, people: [FULL.people[0]] }, data: FULL, target: '/team/p2?tab=settings' },
    { query: 'fallback model', name: 'Fallback model', kind: 'agents', url: '/api/employees', empty: [], data: [{ id: 'a1', slug: 'builder', display_name: 'Builder' }], target: '/team/builder?tab=settings' },
    { query: 'turns at once', name: 'Turns at once', kind: 'computers', url: '/api/v2/operations', empty: { computers: [] }, data: { computers: [{ id: 'r1', label: 'Studio' }] }, target: '/settings/computers?open=computer:r1' },
  ];

  it.each(records)('waits for $kind before offering a link to the setting', async ({ query, name, url, data, target }) => {
    let answer: (r: Reply) => void = () => {};
    serve((path) => path === url ? new Promise<Reply>((done) => (answer = done)) : path === '/api/v2/access' ? ok(FULL) : undefined);
    show(<SettingsPage section="general" />, '/settings/general');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Search settings' }), { target: { value: query } });
    expect(await screen.findByText('Finding matching settings…')).toBeTruthy();
    await waitFor(() => expect(read).toContain(url));
    expect(screen.queryByRole('link', { name: new RegExp(name) })).toBeNull();
    answer(ok(data));
    const result = await screen.findByRole('link', { name: new RegExp(name) });
    expect(result.getAttribute('href')).toBe(target);
  });

  it.each(records)('shows no generic setting when $kind is empty', async ({ query, name, url, empty }) => {
    let answer: (r: Reply) => void = () => {};
    serve((path) => path === url ? new Promise<Reply>((done) => (answer = done)) : path === '/api/v2/access' ? ok(FULL) : undefined);
    show(<SettingsPage section="general" />, '/settings/general');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Search settings' }), { target: { value: query } });
    expect(await screen.findByText('Finding matching settings…')).toBeTruthy();
    await waitFor(() => expect(read).toContain(url));
    answer(ok(empty));
    await waitFor(() => expect(screen.queryByText('Finding matching settings…')).toBeNull());
    expect(screen.queryByRole('link', { name: new RegExp(name) })).toBeNull();
  });

  it.each(records)('reports a failed read of $kind without offering a generic setting', async ({ query, name, kind, url }) => {
    serve((path) => path === url ? { status: 500, body: { error: { code: 'internal_error', detail: 'The list is unavailable' } } } : path === '/api/v2/access' ? ok(FULL) : undefined);
    show(<SettingsPage section="general" />, '/settings/general');
    fireEvent.change(await screen.findByRole('textbox', { name: 'Search settings' }), { target: { value: query } });
    expect(await screen.findByText(`Couldn’t load ${kind} for Settings search.`)).toBeTruthy();
    expect(screen.queryByRole('link', { name: new RegExp(name) })).toBeNull();
  });

  it('an address that names a setting lands on it: lit, its control focused, and the address lets go of it', async () => {
    serve();
    queryClient.setQueryData(accessQuery.queryKey, FULL);
    queryClient.setQueryData(screeningQuery.queryKey, { modes: { webhook: 'warn' }, layers: { patterns: true, model: true }, sources: [], recent: [] } as never);
    const router = show(<SettingsPage section="security" open="setting:screening" />, '/settings/security?open=setting:screening');
    const part = await screen.findByRole('region', { name: 'Screening' });
    await waitFor(() => expect(part.contains(document.activeElement)).toBe(true));
    expect(part.closest('.is-lit') ?? part.querySelector('.is-lit')).toBeTruthy();
    await waitFor(() => expect(router.state.location.search).toEqual({}));
  });
});
