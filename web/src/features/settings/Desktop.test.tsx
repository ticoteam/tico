import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { run } from '@/actions/run';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { TicoSection } from './Desktop';
import { GatewayLines } from './Gateway';
import { gatewayQuery, providersQuery } from './queries';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

function show(node: ReactNode) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        {node}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/settings/general'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
}

const bridge = (restart: () => Promise<void>) => ({
  version: '9.9.9',
  platform: 'mac',
  app: {
    updateState: async () => ({ state: 'ready', version: '9.9.10' }),
    restartToUpdate: vi.fn(restart),
    checkForUpdates: async () => {},
    showLog: vi.fn(async () => {}),
    logTail: async () => ({ version: '9.9.9', lines: [] }),
    openAtLogin: vi.fn(async (on?: boolean) => on ?? false),
  },
});

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => queryClient.clear());
afterEach(() => {
  delete (window as { tico?: unknown }).tico;
  vi.unstubAllGlobals();
});

describe('Settings › the desktop app', () => {
  it("a browser shows the company's version only, and the app's actions are refused", async () => {
    show(<TicoSection version="1.2.3" />);
    expect(await screen.findByText('1.2.3')).toBeTruthy();
    expect(screen.queryByText('Desktop app')).toBeNull();
    expect(await run('settings.restartToUpdate', {}, { via: 'click' })).toMatchObject({ ok: false });
  });

  it('the iPhone app shows its own version only: no updater, no open at login, and the actions are refused', async () => {
    (window as { tico?: unknown }).tico = { version: '1.4.0', platform: 'ios' };
    show(<TicoSection version="1.2.3" />);
    expect(await screen.findByText('v1.4.0')).toBeTruthy();
    expect(screen.getByText('App')).toBeTruthy();
    expect(screen.queryByText('Desktop app')).toBeNull();
    expect(screen.queryByText('Open at login')).toBeNull();
    expect(await run('settings.restartToUpdate', {}, { via: 'click' })).toMatchObject({ ok: false });
    expect(await run('settings.openAtLogin', { on: true }, { via: 'click' })).toMatchObject({ ok: false });
  });

  it('shows the version and a ready update; a restart during a call is refused with a plain line', async () => {
    const t = bridge(async () => {
      throw new Error("Error invoking remote method 'app:restart': Error: A call is live. Restart after it ends.");
    });
    (window as { tico?: unknown }).tico = t;
    show(<TicoSection version="9.9.9" />);
    expect(await screen.findByText('9.9.9')).toBeTruthy();
    expect(await screen.findByText('v9.9.9 · v9.9.10 ready')).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Restart to update' })));
    expect(t.app.restartToUpdate).toHaveBeenCalledOnce();
    expect(await screen.findByText('Restart after the call ends')).toBeTruthy();
  });

  it('open at login reads the computer and sets it; Tico cannot press any of these', async () => {
    const t = bridge(async () => {});
    (window as { tico?: unknown }).tico = t;
    show(<TicoSection version="9.9.9" />);
    const sw = await screen.findByRole('switch', { name: 'Open at login' });
    await act(async () => fireEvent.click(sw));
    expect(t.app.openAtLogin).toHaveBeenLastCalledWith(true);
    expect(await run('settings.restartToUpdate', {}, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(t.app.restartToUpdate).not.toHaveBeenCalled();
  });

  it('offers Check for updates in Settings when up to date and updates status after checking', async () => {
    let state: { state: 'none' | 'ready'; version?: string } = { state: 'none' };
    const checkForUpdates = vi.fn(async () => {
      state = { state: 'ready', version: '9.9.10' };
    });
    const t = {
      ...bridge(async () => {}),
      app: {
        ...bridge(async () => {}).app,
        updateState: vi.fn(async () => state),
        checkForUpdates,
      },
    };
    (window as { tico?: unknown }).tico = t;
    show(<TicoSection version="9.9.9" />);
    expect(await screen.findByText('v9.9.9 · up to date')).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Check for updates' })));
    expect(checkForUpdates).toHaveBeenCalledTimes(1);
    expect(await screen.findByText('v9.9.9 · v9.9.10 ready')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Restart to update' })).toBeTruthy();
  });

  it('updates Settings live when the desktop shell pushes update:state changes', async () => {
    let push: ((s: { state: 'none' | 'downloading' | 'ready' | 'error'; version?: string }) => void) | null = null;
    const t = {
      ...bridge(async () => {}),
      app: {
        ...bridge(async () => {}).app,
        updateState: vi.fn(async () => ({ state: 'none' as const })),
        onUpdateState: vi.fn((cb: (s: { state: 'none' | 'downloading' | 'ready' | 'error'; version?: string }) => void) => {
          push = cb;
          return () => {
            push = null;
          };
        }),
      },
    };
    (window as { tico?: unknown }).tico = t;
    show(<TicoSection version="9.9.9" />);
    expect(await screen.findByText('v9.9.9 · up to date')).toBeTruthy();
    await act(async () => push?.({ state: 'ready', version: '9.9.11' }));
    expect(await screen.findByText('v9.9.9 · v9.9.11 ready')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Restart to update' })).toBeTruthy();
  });
});

describe('Settings › Agent Tools @s710', () => {
  it('a new address while a key is saved asks first, and Keep sends it again with the answer', async () => {
    const sent: unknown[] = [];
    vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? '{}')) as { credentials?: string };
      sent.push(body);
      const held = {
        error: { code: 'destination_change', detail: 'Held', name: 'Tico Agent Tools', old: { address: 'https://old.example.test' }, new: { address: 'https://new.example.test' }, credentials: ['Agent Tools key'] },
      };
      const ok = { connected: true, url: 'https://new.example.test', default_url: 'https://default.example.test', editable: true, preview: 'abc…xyz', revision: 3 };
      return new Response(JSON.stringify(body.credentials ? ok : held), { status: body.credentials ? 200 : 409, headers: { 'Content-Type': 'application/json' } });
    });
    queryClient.setQueryData(['me'], { id: 'human:p1', email: 'owner@example.test', role: 'owner', slug: null });
    queryClient.setQueryData(gatewayQuery.queryKey, { connected: true, url: '', default_url: 'https://default.example.test', editable: true, preview: 'abc…xyz', revision: 2 });
    show(<GatewayLines />);
    fireEvent.click(await screen.findByRole('button', { name: 'Change' }));
    expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Save' }).disabled).toBe(true); // nothing typed yet
    fireEvent.change(screen.getByLabelText('Address'), { target: { value: 'https://new.example.test' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText('Change where Tico Agent Tools sends?')).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Keep' })));
    expect(sent).toEqual([
      { url: 'https://new.example.test', expected_revision: 2 },
      { url: 'https://new.example.test', credentials: 'keep', expected_revision: 2 },
    ]);
  });

  const GATEWAY = { connected: true, source: 'settings', automatic: false, url: '', default_url: 'https://default.example.test', editable: true, preview: 'abc…xyz', revision: 2 };

  it('clears a pasted key only once confirmed, and reads the providers again', async () => {
    const calls: string[] = [];
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? 'GET'} ${url}`);
      return Response.json({ ...GATEWAY, connected: false, source: '', preview: '', revision: 3 });
    });
    queryClient.setQueryData(['me'], { id: 'human:p1', email: 'owner@example.test', role: 'owner', slug: null });
    queryClient.setQueryData(gatewayQuery.queryKey, GATEWAY);
    queryClient.setQueryData(providersQuery.queryKey, { enabled: [], default: {}, revision: 1 } as never);
    show(<GatewayLines />);
    fireEvent.click(await screen.findByRole('button', { name: 'Clear key' }));
    const dialog = await screen.findByRole('alertdialog');
    expect(calls.filter((c) => c.startsWith('DELETE'))).toEqual([]);
    await act(async () => fireEvent.click(within(dialog).getByRole('button', { name: 'Clear key' })));
    expect(calls.filter((c) => c.startsWith('DELETE'))).toEqual(['DELETE /api/v2/providers/gateway']);
    expect(await screen.findByText('None')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Clear key' })).toBeNull();
    expect(queryClient.getQueryState(providersQuery.queryKey)?.isInvalidated).toBe(true);
  });

  it('offers no clearing of a key nobody pasted', async () => {
    vi.stubGlobal('fetch', async () => Response.json({ ...GATEWAY, automatic: true }));
    queryClient.setQueryData(['me'], { id: 'human:p1', email: 'owner@example.test', role: 'owner', slug: null });
    queryClient.setQueryData(gatewayQuery.queryKey, { ...GATEWAY, automatic: true });
    show(<GatewayLines />);
    await screen.findByRole('button', { name: 'Change' });
    expect(screen.queryByRole('button', { name: 'Clear key' })).toBeNull();
  });
});
