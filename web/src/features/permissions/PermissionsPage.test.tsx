import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient, type Directory } from '@/data';
import { Route as accessRoute } from '@/routes/permissions';
import { CompanyDefaults } from './CompanyDefaults';
import { PermissionsPage } from './PermissionsPage';
import { capsSearch, loadPermissions, permissionsSearch } from './routing';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const DIR: Directory = {
  actors: [
    { id: 'human:ana', kind: 'person', name: 'Ana', team: 'Leadership', teamId: 'lead' },
    { id: 'human:cara', kind: 'person', name: 'Cara', team: 'Legal', teamId: 'legal', reportsTo: 'human:ana' },
    { id: 'human:eve', kind: 'person', name: 'Eve', team: 'Sales', teamId: 'sales' },
    { id: 'bot:scout', kind: 'agent', name: 'Scout', slug: 'scout', team: 'Legal', teamId: 'legal', reportsTo: 'human:cara' },
  ],
  byId: {},
  teams: [{ id: 'legal', name: 'Legal', parent: '', order: 0, lead: 'human:cara' }],
};
for (const a of DIR.actors) DIR.byId[a.id] = a;

const SUBJECT_ME = {
  subject: { actor: 'human:ana', kind: 'person', id: 'ana', name: 'Ana', role: 'owner', group: 'lead', reports_to: null },
  inspected_via: 'self',
  chain_browser_only: false,
  caller_direct_human: true,
  manages: [{ actor: 'human:cara', kind: 'person', id: 'cara', name: 'Cara', role: 'member', group: 'legal', reports_to: 'human:ana' }],
  groups: [{ id: 'legal', name: 'Legal', member: false, see: true, read: true, write: false, manage: true }],
  bots: [{ bot: 'scout', name: 'Scout', mode: 'private', see: true, read: true, write: true, manage: true, source: 'Org chart (direct access)', chain_browser_only: true }],
  credentials: [{ id: 'cred-1', name: 'Stripe Key', kind: 'api_key', tool_id: 'stripe', level: 'read', source: 'Direct grant' }],
  tools: [{ id: 'stripe', name: 'Stripe', kind: 'api', level: 'read', source: 'Direct grant', can_manage: true }],
  repos: [{ full_name: 'acme/web', access: 'manage', source: 'Owner/Admin' }],
  pages: [],
  mailboxes: [],
  calendars: [],
};

const RESOURCE_BOT = {
  kind: 'bot',
  id: 'scout',
  title: 'Scout',
  summary: 'Agent (private)',
  audience_mode: 'private',
  deep_link: '/team/scout',
  entries: [
    { actor: 'human:ana', kind: 'person', name: 'Ana', see: true, read: true, write: true, manage: true, source: 'Org chart (direct access)', chain_browser_only: true },
  ],
};

const RULES = {
  you: 'owner',
  can_edit_all: true,
  can_edit_admin_rules: true,
  admin_rules: ['topic_fresh', 'org_rule_checks'],
  rules: {
    agent_ops_manages_bots: true,
    support_access: true,
    personal_token_approvals: true,
    bot_owners_give_access: false,
    repository_write_when_asked: false,
    topic_fresh: false,
    delegated_bots_direct: true,
    members_add_bots_and_keys: true,
    // Old names and retired keys the server still reads back: never offered as switches.
    assistant_direct: true,
    agent_ops_direct: true,
    members_store_credentials: true,
    admin_credentials: true,
    member_tokens: true,
  },
  member_bot_limit: 25,
};

const REQUESTS = {
  open_count: 1,
  requests: [
    {
      id: 'req-1',
      subject: 'bot:scout',
      subject_name: 'Scout',
      resource_type: 'repository',
      resource_id: 'acme/web',
      resource_name: 'acme/web',
      level: 'read_write',
      reason: 'Need context',
      requested_by: 'bot:scout',
      state: 'open',
      auto_approved: false,
      created_at: '2026-12-01T10:00:00Z',
      resolved_at: null,
      resolved_by: null,
      can_decide: true,
      can_grant_read_only: true,
      can_take_back: false,
    },
  ],
};

const AUDIT = {
  rows: [
    { id: 'a1', created_at: '2026-12-01T10:00:00Z', actor: 'human:ana', object: 'bot:scout:access', via: null },
    { id: 'a2', created_at: '2026-12-01T10:00:00Z', actor: 'human:ana', object: 'automation:unrelated', via: null },
  ],
  next: null,
};

const writes: { method: string; path: string; body: unknown }[] = [];
const reads: string[] = [];
let resourceStatus = 200;
let resourceLink = RESOURCE_BOT.deep_link;

function serve() {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const path = u.pathname.replace('/api/v2', '');
    const method = init?.method ?? 'GET';
    if (method !== 'GET') {
      writes.push({ method, path, body: JSON.parse(String(init?.body ?? '{}')) });
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    }
    reads.push(path);
    if (path.startsWith('/permissions/resource/') && resourceStatus !== 200) {
      return new Response(JSON.stringify({ error: { code: resourceStatus === 404 ? 'not_found' : 'server_error', detail: resourceStatus === 404 ? 'Not found' : 'Backend down' } }), {
        status: resourceStatus,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    const body =
      path === '/permissions/me' || path.startsWith('/permissions/subject/')
        ? SUBJECT_ME
        : path.startsWith('/permissions/resource/')
          ? { ...RESOURCE_BOT, deep_link: resourceLink }
          : path === '/permissions/explain'
            ? {
                actor: 'human:ana',
                kind: 'bot',
                id: 'scout',
                action: 'read',
                allowed: true,
                reason: 'human:ana may read bot:scout via Org chart (direct access)',
                source: 'Org chart (direct access)',
                chain_browser_only: true,
              }
            : path === '/permissions/rules'
              ? RULES
              : path === '/permissions/requests'
                ? REQUESTS
                : path === '/audit'
                  ? AUDIT
                  : null;
    return new Response(JSON.stringify(body ?? {}), {
      status: body ? 200 : 404,
      headers: { 'Content-Type': 'application/json' },
    });
  });
}

function show(at = '/permissions') {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({
    getParentRoute: () => root,
    path: '/permissions',
    validateSearch: permissionsSearch,
    component: () => <PermissionsPage search={page.useSearch()} />,
  });
  const settings = createRoute({ getParentRoute: () => root, path: '/settings/$section', component: () => <p>Settings</p> });
  const team = createRoute({ getParentRoute: () => root, path: '/team/$who', component: () => <p>Team</p> });
  const router = createRouter({
    routeTree: root.addChildren([page, settings, team]),
    history: createMemoryHistory({ initialEntries: [at] }),
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(keys.directory(), DIR);
  writes.length = 0;
  reads.length = 0;
  resourceStatus = 200;
  resourceLink = RESOURCE_BOT.deep_link;
  serve();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('PermissionsPage', () => {
  it('maps old view names onto the three views and prefetches only the open one', async () => {
    expect(permissionsSearch({ tab: 'resources', kind: 'bot', id: 'scout', actor: 'me', q: 'ana' })).toEqual({
      tab: 'access',
      kind: 'bot',
      id: 'scout',
      actor: 'me',
      q: 'ana',
    });
    expect(permissionsSearch({ tab: 'people' }).tab).toBe('access');
    expect(permissionsSearch({ tab: 'log' }).tab).toBe('requests');
    expect(permissionsSearch({ tab: 'rules' }).tab).toBe('rules');
    expect(permissionsSearch({ tab: 'invalid', kind: 'unknown' })).toEqual({});
    expect(capsSearch({ scope: 'bot:ada', period: 'daily', edit: 'ai_agent' })).toEqual({ tab: 'caps', scope: 'bot:ada', period: 'daily', edit: 'ai_agent' });
    await loadPermissions(queryClient, { tab: 'requests' });
    expect(reads).toContain('/permissions/requests');
    expect(reads).not.toContain('/permissions/me');
    await loadPermissions(queryClient, { tab: 'caps' });
    expect(reads).toContain('/limits');
    expect(reads).not.toContain('/permissions/me');
  });

  it('opens at once: its address starts the reads and waits for none', () => {
    const loader = accessRoute.options.loader as (o: object) => unknown;
    expect(loader({ context: { queryClient }, deps: { tab: 'caps' } })).toBeUndefined();
  });

  it('shares the read its loader just made', async () => {
    reads.length = 0;
    await loadPermissions(queryClient, {});
    show('/permissions');
    expect(await screen.findByRole('button', { name: /^Requests \(1\)/ })).toBeTruthy();
    expect(await screen.findByRole('region', { name: 'People & agents' })).toBeTruthy();
    expect(reads.filter((r) => r.includes('/permissions/me'))).toHaveLength(1);
    expect(reads.filter((r) => r.includes('/permissions/requests'))).toHaveLength(1);
  });

  it('switches between Access, Budgets and Requests in one control', async () => {
    show('/permissions');
    expect(await screen.findByRole('heading', { name: 'Access & Budgets' })).toBeTruthy();
    expect(await screen.findByRole('region', { name: 'People & agents' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Budgets' }));
    await waitFor(() => expect(reads).toContain('/limits'));
    expect(screen.queryByRole('region', { name: 'People & agents' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /^Requests \(1\)/ }));
    expect(await screen.findByRole('region', { name: 'Access requests' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'My access' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Access', pressed: false }));
    expect(await screen.findByRole('region', { name: 'People & agents' })).toBeTruthy();
  });

  it('lists people and agents by team, never by internal id, and opens their access in a pop-up', async () => {
    show('/permissions');
    const people = await screen.findByRole('group', { name: 'People' });
    expect(await within(people).findByText('Cara')).toBeTruthy();
    expect(within(people).getByText('Legal')).toBeTruthy();
    expect(within(screen.getByRole('group', { name: 'Agents' })).getByText('Scout')).toBeTruthy();
    expect(screen.queryByText(/human:|bot:/)).toBeNull();
    expect(screen.queryByText('Inspect')).toBeNull();
    expect(screen.queryByText(/Signed in as/)).toBeNull();

    fireEvent.click(within(people).getByRole('button', { name: /Cara/ }));
    const dialog = await screen.findByRole('dialog', { name: "Ana's access" });
    expect(reads).toContain('/permissions/subject/human%3Acara');
    for (const name of ['Manages', 'Teams', 'Agents', 'Tools', 'Keys & logins', 'Repositories']) {
      expect(within(dialog).getByRole('group', { name })).toBeTruthy();
    }
    expect(within(dialog).queryByRole('group', { name: 'Pages' })).toBeNull();
    expect(within(dialog).queryByText('Access check')).toBeNull();
    const agents = within(dialog).getByRole('group', { name: 'Agents' });
    expect(within(agents).getByText('Can manage')).toBeTruthy();
    expect(within(agents).getByText('from the org chart')).toBeTruthy();
    expect(within(within(dialog).getByRole('group', { name: 'Keys & logins' })).getByText('Read only')).toBeTruthy();
    expect(within(dialog).getByText('Owner, Leadership')).toBeTruthy();
  });

  it('turns a thing named in someone\'s access into who can use it, in the same pop-up, with Back to them', async () => {
    show('/permissions?actor=me');
    const dialog = await screen.findByRole('dialog', { name: "Ana's access" });
    fireEvent.click(within(within(dialog).getByRole('group', { name: 'Agents' })).getByRole('button', { name: 'Scout' }));
    const who = await screen.findByRole('dialog', { name: 'Who can use Scout' });
    expect(await within(who).findByText('Agent (private)')).toBeTruthy();
    expect(reads).toContain('/permissions/resource/bot/scout');
    expect(within(who).getByText('Can manage')).toBeTruthy();
    fireEvent.click(within(who).getByRole('button', { name: '← Back' }));
    expect(await screen.findByRole('dialog', { name: "Ana's access" })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('opens an old resource address as who can use it and hides stale data on errors', async () => {
    show('/permissions?tab=resources&kind=bot&id=scout');
    const who = await screen.findByRole('dialog', { name: 'Who can use Scout' });
    expect(await within(who).findByText('Agent (private)')).toBeTruthy();
    expect(within(who).getByRole('link', { name: 'Open Scout' }).getAttribute('href')).toBe('/team/scout');
    expect(within(who).queryByRole('button', { name: '← Back' })).toBeNull();

    cleanup();
    resourceStatus = 500;
    show('/permissions?tab=resources&kind=bot&id=scout');
    expect(await screen.findByText("Access didn't load · server error")).toBeTruthy();
    expect(screen.queryByText('Agent (private)')).toBeNull();
  });

  it('keeps a resource link\'s search, and opens a page or file over the pop-up instead of leaving for Files', async () => {
    resourceLink = '/library/tools?tool=stripe';
    show('/permissions?tab=resources&kind=bot&id=scout');
    let who = await screen.findByRole('dialog', { name: 'Who can use Scout' });
    expect((await within(who).findByRole('link', { name: 'Open Scout' })).getAttribute('href')).toBe('/library/tools?tool=stripe');

    cleanup();
    queryClient.clear();
    queryClient.setQueryData(keys.directory(), DIR);
    resourceLink = '/library/pages?file=file-abc123';
    show('/permissions?tab=resources&kind=bot&id=scout');
    who = await screen.findByRole('dialog', { name: 'Who can use Scout' });
    const open = await within(who).findByRole('link', { name: 'Open Scout' });
    expect(open.getAttribute('href')).toBe('/library/files?file=file-abc123');
    // a plain click is the file viewer's: the link's own navigation is cancelled
    expect(fireEvent.click(open)).toBe(false);
  });

  it('says each failed read in one line, never over loading bars', async () => {
    queryClient.removeQueries({ queryKey: keys.directory() });
    vi.stubGlobal('fetch', async () => Response.json({ error: { code: 'server_error', detail: 'Down' } }, { status: 500 }));
    show('/permissions');
    const card = await screen.findByRole('region', { name: /People & agents/ });
    expect(await within(card).findByText("Your access didn't load · server error")).toBeTruthy();
    expect(await within(card).findByText("People & agents didn't load · server error")).toBeTruthy();
    expect(within(card).queryByRole('status')).toBeNull();
    cleanup();
    show('/permissions?tab=requests');
    expect(await screen.findByText("Access requests didn't load · server error")).toBeTruthy();
  });

  it('shows and toggles the company rules in Company defaults', async () => {
    const root = createRootRoute({ component: CompanyDefaults });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/rules'] }) });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText('Agent limit per member')).toBeTruthy();
    const sw = await screen.findByRole('switch', { name: 'Tico support access' });
    fireEvent.click(sw);
    await waitFor(() => expect(writes).toContainEqual({ method: 'PUT', path: '/access/rules', body: { support_access: false } }));
    fireEvent.click(await screen.findByRole('switch', { name: 'Direct delegated writes' }));
    await waitFor(() => expect(writes).toContainEqual({ method: 'PUT', path: '/access/rules', body: { delegated_bots_direct: false } }));
    fireEvent.click(await screen.findByRole('switch', { name: 'Members add agents and keys' }));
    await waitFor(() => expect(writes).toContainEqual({ method: 'PUT', path: '/access/rules', body: { members_add_bots_and_keys: false } }));
    fireEvent.click(await screen.findByRole('switch', { name: 'Personal API approvals' }));
    await waitFor(() => expect(writes).toContainEqual({ method: 'PUT', path: '/access/rules', body: { personal_token_approvals: false } }));
    fireEvent.click(await screen.findByRole('switch', { name: 'Agent owners give access' }));
    await waitFor(() => expect(writes).toContainEqual({ method: 'PUT', path: '/access/rules', body: { bot_owners_give_access: true } }));
    fireEvent.click(await screen.findByRole('switch', { name: 'Repository write when asked' }));
    await waitFor(() => expect(writes).toContainEqual({ method: 'PUT', path: '/access/rules', body: { repository_write_when_asked: true } }));
    expect(screen.queryByText('Direct Tico writes')).toBeNull();
    expect(screen.queryByText('Admins manage credentials')).toBeNull();
    expect(screen.queryByText('Personal API tokens')).toBeNull();
  });

  it('says requests in plain words and keeps what changed folded, by name', async () => {
    show('/permissions?tab=requests');
    expect(await screen.findByText('Scout asked for read & write access to acme/web')).toBeTruthy();
    expect(screen.getByText('Waiting')).toBeTruthy();
    expect(screen.queryByText("Scout's access")).toBeNull();
    fireEvent.click(within(screen.getByRole('region', { name: 'What changed' })).getByRole('button', { expanded: false }));
    expect(await screen.findByText("Scout's access")).toBeTruthy();
    expect(screen.getByText('by Ana')).toBeTruthy();
    expect(screen.queryByText(/automation:unrelated|bot:scout/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Grant Scout read access to acme/web' }));
    await waitFor(() => expect(writes).toContainEqual({ method: 'POST', path: '/access-requests/req-1/grant', body: { level: 'read' } }));
  });
});
