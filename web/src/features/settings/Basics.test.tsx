import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { accessQuery, directorySyncQuery, type AccessView, type DirectoryView } from './queries';
import { SettingsPage } from './SettingsPage';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

type Reply = { status: number; body: unknown };
let sent: { url: string; method: string; body: unknown }[] = [];

function serve(reply: (url: string, method: string, body: unknown) => Reply | undefined = () => undefined) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body;
    if (method !== 'GET') sent.push({ url: String(url), method, body });
    const r = reply(String(url), method, body) ?? { status: 200, body: {} };
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(node: ReactNode, at: string) {
  const root = createRootRoute({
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
}

async function pick(box: HTMLElement, name: RegExp) {
  fireEvent.click(box);
  const option = await screen.findByRole('option', { name });
  fireEvent.pointerDown(option, { pointerType: 'mouse' });
  fireEvent.click(option);
}

const ACCESS: AccessView = {
  owner: { email: 'owner@example.test', person: 'p1' },
  people: [{ id: 'p1', name: 'Ana Test', email: 'ana@example.test', left: false, owner: true, role: 'admin', sign_in: true }],
  allowed: [],
  allowed_domains: [],
  revision: 1,
  rules: {},
  you: 'owner',
  invites: {},
  invite_email: true,
};

const baseSync = (over: Partial<DirectoryView> = {}): DirectoryView => ({
  source: '',
  filter: { groups: [], org_units: [], domains: [] },
  interval_minutes: 360,
  mass_leave_limit: 10,
  revision: 1,
  last: {},
  confirmed: false,
  credentials: { google: { configured: false, hint: '' }, entra: { configured: false, hint: '' } },
  scim: { enabled: false, created_at: '', url: 'https://tico.example.test/scim/v2' },
  ...over,
});

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

beforeEach(() => {
  sent = [];
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:p1', email: 'ana@example.test', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(['config'], { company_name: 'Sample Co', owner_email: 'owner@example.test', version: '0.0.1', app_name: 'Tico', public_url: '' });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('Settings › Directory sync SCIM & save fixes', () => {
  it('selecting SCIM without a token does not save before token creation, then saves SCIM after Make token while keeping token visible', async () => {
    let state = baseSync();
    serve((url, method, body) => {
      if (url === '/api/v2/directory' && method === 'GET') return { status: 200, body: state };
      if (url === '/api/v2/directory/scim-token' && method === 'POST') {
        state = { ...state, scim: { ...state.scim, enabled: true, created_at: '2026-02-01T00:00:00Z' } };
        return { status: 200, body: { token: 'scim_secret_once' } };
      }
      if (url === '/api/v2/directory' && method === 'PUT') {
        if (!state.scim.enabled) return { status: 422, body: { error: { code: 'credentials', detail: 'Create the SCIM token first' } } };
        const req = body as { source: DirectoryView['source'] };
        state = { ...state, source: req.source, revision: state.revision + 1 };
        return { status: 200, body: { revision: state.revision } };
      }
      return undefined;
    });
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    queryClient.setQueryData(directorySyncQuery.queryKey, state);
    show(<SettingsPage section="people" />, '/settings/people');

    fireEvent.click(await screen.findByRole('button', { name: /Directory sync/i }));
    await pick(await screen.findByRole('combobox', { name: 'People from' }), /^SCIM$/);

    // Must not fire doomed PUT /api/v2/directory before token exists
    expect(sent.filter((s) => s.url === '/api/v2/directory' && s.method === 'PUT')).toHaveLength(0);

    fireEvent.click(await screen.findByRole('button', { name: 'Make token' }));

    // Token dialog shows AND survives revision bump from saving source='scim'
    expect(await screen.findByText('scim_secret_once')).toBeTruthy();
    await waitFor(() =>
      expect(sent.find((s) => s.url === '/api/v2/directory' && s.method === 'PUT')).toMatchObject({
        body: expect.objectContaining({ source: 'scim' }),
      }),
    );
    expect(screen.getByText('scim_secret_once')).toBeTruthy();
  });

  it('hides Sync now when v.source is scim', async () => {
    const scimView = baseSync({ source: 'scim', scim: { enabled: true, created_at: '2026-01-01T00:00:00Z', url: 'https://tico.example.test/scim/v2' } });
    serve((url) => (url === '/api/v2/directory' ? { status: 200, body: scimView } : undefined));
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    queryClient.setQueryData(directorySyncQuery.queryKey, scimView);
    show(<SettingsPage section="people" />, '/settings/people');

    await screen.findByRole('button', { name: 'Replace token' });
    expect(screen.queryByRole('button', { name: 'Sync now' })).toBeNull();
  });

  it('does not send stale Google credentials when switching from unconfigured Google to configured Entra, and reverts source on save error', async () => {
    const view = baseSync({
      source: '',
      credentials: {
        google: { configured: false, hint: '' },
        entra: { configured: true, hint: 'tenant-1' },
      },
    });
    serve((url, method) => {
      if (url === '/api/v2/directory' && method === 'PUT') return { status: 500, body: { error: { code: 'boom', detail: 'Server error' } } };
      if (url === '/api/v2/directory') return { status: 200, body: view };
      return undefined;
    });
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    queryClient.setQueryData(directorySyncQuery.queryKey, view);
    show(<SettingsPage section="people" />, '/settings/people');

    fireEvent.click(await screen.findByRole('button', { name: /Directory sync/i }));
    const select = await screen.findByRole('combobox', { name: 'People from' });

    // Pick unconfigured Google first -> sets asking = KEY_FIELDS.google
    await pick(select, /Google Workspace/);
    expect(await screen.findByLabelText('Admin it acts as')).toBeTruthy();

    // Now switch to already-configured Entra -> must NOT include Google's empty credentials
    await pick(select, /Microsoft Entra ID/);
    await waitFor(() => expect(sent.some((s) => s.url === '/api/v2/directory' && s.method === 'PUT')).toBe(true));
    const put = sent.find((s) => s.url === '/api/v2/directory' && s.method === 'PUT')!;
    expect((put.body as Record<string, unknown>).source).toBe('entra');
    expect((put.body as Record<string, unknown>).credentials).toBeUndefined();

    // Since PUT failed (500), local source reverts to v.source ('Off')
    await waitFor(() => expect(select.textContent).toContain('Off'));
  });
});

describe('Settings › Retired rule overrides', () => {
  it('shows active retired restrictions with a Clear button for the owner and sends DELETE /api/v2/access/rules/retired/{key}', async () => {
    const withRetired: AccessView = {
      ...ACCESS,
      rules: { admin_sql: false },
      retired_overrides: [
        {
          key: 'admin_sql',
          value: false,
          label: 'Admins see SQL',
          restriction: 'Admins cannot query SQL until this retired restriction is cleared.',
          removable: true,
        },
      ],
    };
    serve((url, method) => {
      if (url === '/api/v2/access/rules/retired/admin_sql' && method === 'DELETE') {
        return { status: 200, body: { rules: { admin_sql: true }, retired_overrides: [] } };
      }
      if (url === '/api/v2/access' && method === 'GET') {
        return { status: 200, body: { ...ACCESS, rules: { admin_sql: true }, retired_overrides: [] } };
      }
      return undefined;
    });
    queryClient.setQueryData(accessQuery.queryKey, withRetired);
    queryClient.setQueryData(directorySyncQuery.queryKey, baseSync());
    show(<SettingsPage section="people" />, '/settings/people');

    expect(await screen.findByText('Retired restrictions')).toBeTruthy();
    expect(screen.getByText('Admins see SQL')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Clear' }));

    await waitFor(() =>
      expect(sent.find((s) => s.url === '/api/v2/access/rules/retired/admin_sql' && s.method === 'DELETE')).toBeTruthy(),
    );
  });
});

describe('Settings › Account › One-time API token Copy', () => {
  const SECRET = 'tico_one_time_secret_123';

  async function openNewTokenDialog() {
    serve((url, method) =>
      url.endsWith('/api/v2/me/tokens')
        ? method === 'POST'
          ? { status: 200, body: { id: 't2', token: SECRET, label: 'CI', expires_at: null } }
          : { status: 200, body: { tokens: [], can_create: true } }
        : { status: 200, body: { people: [] } },
    );
    show(<SettingsPage section="account" />, '/settings/account');
    fireEvent.click(await screen.findByRole('button', { name: 'Make token' }));
    const make = await screen.findByRole('dialog', { name: 'Make a token' });
    fireEvent.change(within(make).getByLabelText('Name'), { target: { value: 'CI' } });
    fireEvent.click(within(make).getByRole('button', { name: 'Make' }));
    return screen.findByRole('dialog', { name: 'Your new token' });
  }

  it('keeps the token dialog open and toasts an error when clipboard.writeText rejects', async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockRejectedValue(new Error('denied')) },
    });
    const dlg = await openNewTokenDialog();
    fireEvent.click(within(dlg).getByRole('button', { name: 'Copy' }));

    await waitFor(() => expect(document.querySelector('.toast')?.textContent).toBeTruthy());
    expect(screen.getByRole('dialog', { name: 'Your new token' })).toBeTruthy();
    expect(within(dlg).getByLabelText('Token').textContent).toBe(SECRET);
  });

  it('keeps the token dialog open and toasts an error when navigator.clipboard is unavailable', async () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: undefined,
    });
    const dlg = await openNewTokenDialog();
    fireEvent.click(within(dlg).getByRole('button', { name: 'Copy' }));

    await waitFor(() => expect(document.querySelector('.toast')?.textContent).toBeTruthy());
    expect(screen.getByRole('dialog', { name: 'Your new token' })).toBeTruthy();
  });

  it('closes the token dialog only after clipboard.writeText succeeds', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    const dlg = await openNewTokenDialog();
    fireEvent.click(within(dlg).getByRole('button', { name: 'Copy' }));

    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Your new token' })).toBeNull());
    expect(writeText).toHaveBeenCalledWith(SECRET);
  });
});

describe('Settings › Account › Ask before acting', () => {
  it('waits for the server before showing the new Ask before acting state', async () => {
    let askFirst = false;
    let resolvePut: ((reply: Reply) => void) | undefined;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body;
      if (method !== 'GET') sent.push({ url: String(url), method, body });
      if (url === '/api/v2/me/assistant' && method === 'GET') {
        return new Response(JSON.stringify({ ask_first: askFirst }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url === '/api/v2/me/assistant' && method === 'PUT') {
        const reply = await new Promise<Reply>((resolve) => {
          resolvePut = resolve;
        });
        return new Response(JSON.stringify(reply.body), { status: reply.status, headers: { 'Content-Type': 'application/json' } });
      }
      if (url === '/api/v2/me/tokens') {
        return new Response(JSON.stringify({ tokens: [], can_create: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ people: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    show(<SettingsPage section="account" />, '/settings/account');
    const toggle = await screen.findByRole('switch', { name: 'Ask before acting' });
    expect(screen.getByText('Your Assistant shows a Confirm card first.')).toBeTruthy();
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    fireEvent.click(toggle);
    await waitFor(() => expect(sent).toContainEqual({ url: '/api/v2/me/assistant', method: 'PUT', body: { ask_first: true } }));
    // Still off until the server confirms.
    expect(toggle.getAttribute('aria-checked')).toBe('false');

    askFirst = true;
    resolvePut?.({ status: 200, body: { ask_first: true } });
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
  });

  it('defaults Agents approve on my behalf to on and lets the user toggle it off', async () => {
    let prefValue: boolean | null = null;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body;
      if (method !== 'GET') sent.push({ url: String(url), method, body });
      if (url === '/api/v2/me/assistant' && method === 'GET') {
        return new Response(JSON.stringify({ ask_first: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url === '/api/v2/preferences/approvals.agents' && method === 'GET') {
        return new Response(JSON.stringify({ key: 'approvals.agents', value: prefValue }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url === '/api/v2/preferences/approvals.agents' && method === 'POST') {
        prefValue = body.value;
        return new Response(JSON.stringify({ key: 'approvals.agents', value: prefValue }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      if (url === '/api/v2/me/tokens') {
        return new Response(JSON.stringify({ tokens: [], can_create: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ people: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    show(<SettingsPage section="account" />, '/settings/account');
    const toggle = await screen.findByRole('switch', { name: 'Agents approve on my behalf' });
    expect(toggle.getAttribute('aria-checked')).toBe('true');

    fireEvent.click(toggle);
    await waitFor(() =>
      expect(sent).toContainEqual({ url: '/api/v2/preferences/approvals.agents', method: 'POST', body: { value: false } }),
    );
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('false'));
  });
});
