import '@/actions';
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider, useSearch } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { GITHUB_WHY } from './githubReturn';
import { GITHUB_RETURNS, toolsSearch } from './search';
import { ToolsPage } from './ToolsPage';

/* GitHub's return to Tools: said once from the server's read, then taken out of the address. */

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

// Made-up tools only.
const githubRow = (tone: 'ok' | 'wait' | 'idle') => ({
  id: 'github',
  kind: 'github',
  name: 'GitHub',
  detail: 'sample-org',
  way: 'GitHub App',
  status: { tone, text: tone === 'ok' ? 'On' : tone === 'wait' ? 'Waiting' : 'Off' },
  who: [],
  who_total: 0,
  needs_you: false,
  href: '',
});
function serve(rows: unknown[], authorized = false, website?: (url: string, method: string) => unknown) {
  const reads: string[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    reads.push(String(url));
    const site = website?.(url, init?.method ?? 'GET');
    if (site instanceof Response) return site;
    const github = (rows as { kind?: string; status?: { tone?: string } }[]).find((r) => r.kind === 'github');
    const body = site ?? (String(url).includes('/tool-index')
      ? { rows }
      : String(url).endsWith('/github/app') && github
        ? { connected: true, org: 'sample-org', installed: github.status?.tone === 'ok', administration: true, authorized }
        : {});
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  return reads;
}

function show(at: string) {
  const Tools = () => <ToolsPage search={toolsSearch(useSearch({ strict: false }))} />;
  const router = createRouter({ routeTree: createRootRoute({ component: Tools }), history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}
const query = (router: ReturnType<typeof show>) => Object.fromEntries(new URL(router.state.location.href, 'http://x').searchParams);
const toastOf = (text: string) => screen.findByText((_, el) => el?.tagName === 'SPAN' && el.textContent === text);

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("GitHub's return", () => {
  it('keeps only known words', () => {
    for (const w of GITHUB_RETURNS) expect(toolsSearch({ tool: 'github', github: w })).toEqual({ tool: 'github', github: w });
    expect(toolsSearch({ github: '<script>' })).toEqual({ github: 'other' });
  });

  it('says installed only when the tool index read again says GitHub is on, then cleans the address', async () => {
    const reads = serve([githubRow('ok')]);
    const router = show('/library/tools?tool=github&github=installed');
    expect(await toastOf('Installed: GitHub')).toBeTruthy();
    await waitFor(() => expect(query(router)).toEqual({ tool: 'github' }));
    expect(reads.filter((u) => u.includes('/tool-index')).length).toBeGreaterThan(0);
  });

  it('does not take "connected" from the address: an App still waiting says to install it', async () => {
    serve([githubRow('wait')]);
    const router = show('/library/tools?tool=github&github=connected');
    expect(await screen.findByText(GITHUB_WHY.pending as string)).toBeTruthy();
    // the owner's GitHub app section offers the install
    expect(await screen.findByRole('button', { name: 'Install' })).toBeTruthy();
    expect(screen.queryByText(/^Connected/)).toBeNull();
    await waitFor(() => expect(query(router)).toEqual({ tool: 'github' }));
  });

  it.each(['declined', 'finish', 'again', 'expired'] as const)('says what %s means in the GitHub panel', async (word) => {
    serve([githubRow('ok')]);
    const router = show(`/library/tools?tool=github&github=${word}`);
    expect(await screen.findByText(GITHUB_WHY[word] as string)).toBeTruthy();
    await waitFor(() => expect(query(router)).toEqual({ tool: 'github' }));
  });

  it("says authorized only when the server's read of the App says authorized", async () => {
    serve([githubRow('wait')], true);
    show('/library/tools?tool=github&github=authorized');
    expect(await toastOf('Authorized: GitHub')).toBeTruthy();
    cleanup();
    queryClient.clear();
    // The App kept (and even installed) is not the sign-in held.
    const reads = serve([githubRow('ok')], false);
    const kept = show('/library/tools?tool=github&github=authorized');
    await waitFor(() => expect(query(kept)).toEqual({ tool: 'github' }));
    await waitFor(() => expect(reads.some((u) => u.endsWith('/api/v2/github/app'))).toBe(true));
    await act(async () => {});
    expect(screen.queryByText(/^Authorized/)).toBeNull();
    cleanup();
    queryClient.clear();
    serve([]);
    const router = show('/library/tools?tool=github&github=authorized');
    await waitFor(() => expect(query(router)).toEqual({ tool: 'github' }));
    expect(screen.queryByText(/^Authorized/)).toBeNull();
    expect(screen.queryByRole('heading', { name: 'Not connected' })).toBeNull();
  });

  it('ignores an unknown word and only cleans the address', async () => {
    serve([githubRow('ok')]);
    const router = show('/library/tools?kind=github&github=%3Cimg%20src%3Dx%3E');
    await waitFor(() => expect(query(router)).toEqual({ kind: 'github' }));
    expect(document.body.innerHTML).not.toContain('img src');
    expect(screen.queryByText(/: GitHub$/)).toBeNull();
  });
});

describe('opening a website account', () => {
  const account = (id: string, can_open: boolean, has_password = false, state = 'unknown') => ({
    id,
    username: `user-${id}`,
    kind: 'shared',
    holder: null,
    access: [],
    all_bots: false,
    can_manage: true,
    can_open,
    can_use: true,
    has_password,
    has_totp: false,
    session: { state },
  });

  function showWebsite(accounts: ReturnType<typeof account>[]) {
    const detail = {
      tool: { id: 'w1', name: 'Sample site', sites: ['example.com'], kind: 'website', central_only: false },
      accounts,
      can_manage: true,
      can_set_audience: false,
      private: false,
      status: { tone: 'neutral', label: 'Ready' },
      host: { runner_id: 'r1', label: 'Browser host', online: true },
      recent: [],
    };
    const opened: string[] = [];
    serve([{ ...githubRow('ok'), id: 'website:w1', kind: 'website', name: 'Sample site' }], false, (url, method) => {
      if (url === '/api/v2/website-tools/w1') return detail;
      if (method === 'POST' && url.endsWith('/browser')) {
        opened.push(url);
        return { ok: true, where: 'central' };
      }
      if (url.endsWith('/browser/frame')) return new Response(null, { status: 204 });
      return undefined;
    });
    show('/library/tools?tool=website:w1');
    return opened;
  }

  it('opens the live browser to sign in without a saved password and offers to add one', async () => {
    const opened = showWebsite([account('a1', true)]);
    const add = await screen.findByRole('button', { name: 'Add password' });
    expect(screen.getByText('Sign-in not confirmed')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Replace login|Open browser/ })).toBeNull();
    fireEvent.click(add);
    const password = await screen.findByRole('dialog', { name: 'Add password' });
    expect(within(password).getByLabelText('Password')).toBeTruthy();
    fireEvent.click(within(password).getByRole('button', { name: 'Cancel' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in' }));
    const browser = await screen.findByRole('dialog', { name: 'Sample site' });
    expect(within(browser).getByRole('button', { name: 'Take control' })).toBeTruthy();
    await waitFor(() => expect(opened).toEqual(['/api/v2/website-tools/w1/accounts/a1/browser']));
  });

  it.each([
    { hasPassword: true, state: 'unknown' },
    { hasPassword: false, state: 'signed_in' },
  ])('keeps Open browser and Replace login with password $hasPassword and session $state', async ({ hasPassword, state }) => {
    showWebsite([account('a1', true, hasPassword, state)]);
    expect(await screen.findByRole('button', { name: 'Open browser' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Replace login' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sign in' })).toBeNull();
  });

  it('offers no browser action when the account cannot be opened', async () => {
    showWebsite([account('a1', false), account('a2', false, true)]);
    expect(await screen.findByRole('button', { name: 'Add password' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Replace login' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Sign in|Open browser/ })).toBeNull();
  });
});
