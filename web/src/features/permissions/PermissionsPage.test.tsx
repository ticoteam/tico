import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient, type Directory } from '@/data';
import { PermissionsPage } from './PermissionsPage';
import { permissionsSearch } from './routing';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

const DIR: Directory = {
  actors: [
    { id: 'human:ana', kind: 'person', name: 'Ana', team: 'Leadership', teamId: 'lead' },
    { id: 'human:cara', kind: 'person', name: 'Cara', team: 'Legal', teamId: 'legal', reportsTo: 'human:ana' },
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
  bots: [{ bot: 'scout', name: 'Scout', mode: 'private', see: true, read: true, write: true, manage: true, source: 'Org chart (browser only)', chain_browser_only: true }],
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
    { actor: 'human:ana', kind: 'person', name: 'Ana', see: true, read: true, write: true, manage: true, source: 'Org chart (browser only)', chain_browser_only: true },
  ],
};

const RULES = {
  you: 'owner',
  can_edit_all: true,
  can_edit_admin_rules: true,
  admin_rules: ['topic_fresh', 'org_rule_checks'],
  rules: { agent_ops_manages_bots: true, support_access: true, topic_fresh: false },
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
      level: 'read',
      reason: 'Need context',
      requested_by: 'bot:scout',
      state: 'open',
      auto_approved: false,
      created_at: '2026-12-01T10:00:00Z',
      resolved_at: null,
      resolved_by: null,
      can_decide: true,
    },
  ],
};

const AUDIT = {
  rows: [{ id: 'a1', created_at: '2026-12-01T10:00:00Z', actor: 'human:ana', object: 'bot:scout:access', via: null }],
  next: null,
};

const writes: { method: string; path: string; body: unknown }[] = [];

function serve() {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const path = u.pathname.replace('/api/v2', '');
    const method = init?.method ?? 'GET';
    if (method !== 'GET') {
      writes.push({ method, path, body: JSON.parse(String(init?.body ?? '{}')) });
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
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
                reason: 'human:ana may read bot:scout via Org chart (browser only)',
                source: 'Org chart (browser only)',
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
  serve();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('PermissionsPage', () => {
  it('validates search params cleanly', () => {
    expect(permissionsSearch({ tab: 'resources', kind: 'bot', id: 'scout', actor: 'me', q: 'ana' })).toEqual({
      tab: 'resources',
      kind: 'bot',
      id: 'scout',
      actor: 'me',
      q: 'ana',
    });
    expect(permissionsSearch({ tab: 'invalid', kind: 'unknown' })).toEqual({});
  });

  it('renders People & agents tab, opens My access drawer, and explains access with chain badge', async () => {
    show('/permissions');
    expect(await screen.findByRole('heading', { name: 'Permissions' })).toBeTruthy();
    expect(await screen.findByText('Cara')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'My access' }));
    expect(await screen.findByText('Stripe Key')).toBeTruthy();
    expect(await screen.findByText('Org chart (browser only)')).toBeTruthy();
  });

  it('inspects a resource on Resources tab', async () => {
    show('/permissions?tab=resources&kind=bot&id=scout');
    expect(await screen.findByText('Agent (private)')).toBeTruthy();
    expect(await screen.findByText('Org chart (browser only)')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open resource' }).getAttribute('href')).toBe('/team/scout');
  });

  it('shows and toggles company rules on Rules & defaults tab', async () => {
    show('/permissions?tab=rules');
    expect(await screen.findByText('Agent limit per member')).toBeTruthy();
    const sw = await screen.findByRole('switch', { name: 'Tico support access' });
    fireEvent.click(sw);
    await waitFor(() => expect(writes).toContainEqual({ method: 'PUT', path: '/access/rules', body: { support_access: false } }));
  });

  it('shows pending access requests and audit log, and grants a request', async () => {
    show('/permissions?tab=requests');
    expect(await screen.findByText(/Scout requested read on acme\/web/)).toBeTruthy();
    expect(await screen.findByText('bot:scout:access')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Grant' }));
    await waitFor(() => expect(writes).toContainEqual({ method: 'POST', path: '/access-requests/req-1/grant', body: {} }));
  });
});
