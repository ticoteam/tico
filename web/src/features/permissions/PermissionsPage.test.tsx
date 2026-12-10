import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient, type Directory } from '@/data';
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
          ? RESOURCE_BOT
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

  it('switches between Access, Caps & Budgets and Requests & Log in one control', async () => {
    show('/permissions');
    expect(await screen.findByRole('heading', { name: 'Access & Limits' })).toBeTruthy();
    expect(await screen.findByRole('region', { name: 'People & agents' })).toBeTruthy();
    expect(screen.getByRole('region', { name: 'Inspect a resource' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Caps & Budgets' }));
    await waitFor(() => expect(reads).toContain('/limits'));
    expect(screen.queryByRole('region', { name: 'People & agents' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /^Requests & Log/ }));
    expect(await screen.findByRole('region', { name: 'Access requests' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'My access' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Access', pressed: false }));
    expect(await screen.findByRole('region', { name: 'People & agents' })).toBeTruthy();
  });

  it('renders People & agents on Access, opens My access drawer with groups, and explains access with live status', async () => {
    show('/permissions');
    expect(await screen.findByText('Cara')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'My access' }));
    expect(await screen.findByText('Stripe Key')).toBeTruthy();
    expect(await screen.findByText('Groups (1)')).toBeTruthy();
    expect(await screen.findByText('Org chart (direct access)')).toBeTruthy();
  });

  it('inspects a resource from an old Resources address and hides stale data on 404/500 errors', async () => {
    show('/permissions?tab=resources&kind=bot&id=scout');
    expect(await screen.findByText('Agent (private)')).toBeTruthy();
    expect(await screen.findByText('Org chart (direct access)')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open resource' }).getAttribute('href')).toBe('/team/scout');

    // Blocker 11 + Should-fix 9: 500 error renders alert and does not leave stale resource data visible
    cleanup();
    resourceStatus = 500;
    show('/permissions?tab=resources&kind=bot&id=scout');
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(screen.queryByText('Agent (private)')).toBeNull();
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
    expect(screen.queryByText('Direct Tico writes')).toBeNull();
    expect(screen.queryByText('Admins manage credentials')).toBeNull();
    expect(screen.queryByText('Personal API tokens')).toBeNull();
  });

  it('shows pending access requests with accessible actions and filters audit log to permission objects', async () => {
    show('/permissions?tab=requests');
    expect(await screen.findByText(/Scout requested read_write on acme\/web/)).toBeTruthy();
    expect(await screen.findByText('bot:scout:access')).toBeTruthy();
    expect(screen.queryByText('automation:unrelated')).toBeNull();

    // Distinct accessible labels for Grant and Read only
    fireEvent.click(screen.getByRole('button', { name: 'Grant Scout read access to acme/web' }));
    await waitFor(() => expect(writes).toContainEqual({ method: 'POST', path: '/access-requests/req-1/grant', body: { level: 'read' } }));
  });
});
