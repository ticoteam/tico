import { QueryClientProvider } from '@tanstack/react-query';
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { meQuery, queryClient } from '@/data';
import { SettingsPage } from './SettingsPage';

type Reply = { status: number; body: unknown };
const ok = (body: unknown): Reply => ({ status: 200, body });

let routeReply: (url: string, init?: RequestInit) => Reply | undefined = () => undefined;
const calls: Array<{ url: string; method: string; body?: unknown }> = [];

function show(at = '/settings/status?view=monitor') {
  const root = createRootRoute();
  const page = createRoute({
    getParentRoute: () => root,
    path: '/settings/$section',
    validateSearch: (raw: Record<string, unknown>) => raw,
    component: () => {
      const search = page.useSearch() as Record<string, string | undefined>;
      return (
        <SettingsPage
          section="status"
          statusView="monitor"
          open={search.open}
          monitor={{
            tab: search.tab as 'activity' | 'people' | 'refusals' | undefined,
            range: search.range as '24h' | '7d' | '30d' | undefined,
            filter: search.filter as 'all' | 'issues' | 'refusals' | undefined,
            person: search.person,
            bot: search.bot,
            q: search.q,
            open: search.open,
          }}
        />
      );
    },
  });
  const router = createRouter({ routeTree: root.addChildren([page]), history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const ACTIVITY = {
  range: '24h',
  items: [
    {
      id: 'm1:sales',
      message_id: 'm1',
      at: '2026-12-09T18:00:00Z',
      person_id: 'human:ana',
      person_name: 'Ana Sample',
      bot_id: 'sales',
      bot_name: 'Sales Bot',
      channel: 'Slack',
      status: 'soft_refusal',
      status_label: 'Soft Refusal',
      is_issue: true,
      is_refusal: true,
      query: 'Pull stalled deals from Close CRM',
      latency_ms: 4200,
      model: 'claude-sonnet-5.5',
      rule: 'soft:false_no_access',
    },
  ],
  next: null,
  counts: { activity: 1, people: 1, refusals: 1, issues: 1, capped: false, refusals_partial: false },
  bots: [{ id: 'sales', name: 'Sales Bot' }],
};

const DETAIL = {
  ...ACTIVITY.items[0],
  computer: 'cloud-cell-04',
  reply: "I don't have access to Close CRM right now.",
  reply_highlight: "don't have access to Close CRM",
  issue_title: 'Claimed no access to a tool or system',
  issue_body: 'Sales Bot replied with "don\'t have access to Close CRM".',
  thread_link: '/threads/t1',
  steps: [{ state: 'soft', text: 'Soft refusal pattern matched', meta: 'regex' }],
  attempt_id: 'a1',
  task_id: null,
};

const PEOPLE = {
  range: '24h',
  people: [{ person_id: 'human:ana', name: 'Ana Sample', last_active: '2026-12-09T18:00:00Z', surfaces: ['Slack'], queries: 5, issues: 1, refusals: 1 }],
  counts: ACTIVITY.counts,
};

const REFUSALS = {
  range: '24h',
  refusals: [{ kind: 'soft', rule: 'soft:false_no_access', description: 'Claimed no access', bots: ['Sales Bot'], count: 1, stuck: 0, sample_id: 'm1:sales' }],
  counts: ACTIVITY.counts,
};

beforeEach(() => {
  queryClient.clear();
  calls.length = 0;
  queryClient.setQueryData(meQuery.queryKey, { actor: 'human:ana', role: 'owner', name: 'Ana Sample' } as never);
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const method = (init?.method ?? 'GET').toUpperCase();
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
      calls.push({ url, method, body });
      const res = routeReply(url, init) ?? ok({});
      return new Response(JSON.stringify(res.body), { status: res.status, headers: { 'content-type': 'application/json' } });
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('Settings › Monitor', () => {
  it.each([
    ['people', "People didn't load · no access", 'No person activity in this range'],
    ['refusals', "Refusals didn't load · no access", 'No refusals in this range'],
  ])('a %s read that failed says so, not that there is nothing', async (tab, fault, empty) => {
    routeReply = (url) =>
      url.startsWith('/api/v2/debug/activity') ? ok(ACTIVITY) : url.startsWith('/api/v2/debug/') ? { status: 403, body: { error: { code: 'forbidden', detail: 'No.' } } } : ok({});
    show(`/settings/status?view=monitor&tab=${tab}`);
    expect(await screen.findByText(fault)).toBeTruthy();
    expect(screen.queryByText(empty)).toBeNull();
  });

  it('renders activity with highlighted soft refusal and switches across People and Refusals tabs', async () => {
    routeReply = (url) => {
      const decoded = decodeURIComponent(url);
      if (decoded.startsWith('/api/v2/debug/activity/m1:sales')) return ok(DETAIL);
      if (decoded.startsWith('/api/v2/debug/activity')) return ok(ACTIVITY);
      if (decoded.startsWith('/api/v2/debug/people')) return ok(PEOPLE);
      if (decoded.startsWith('/api/v2/debug/refusals')) return ok(REFUSALS);
      return ok({});
    };

    show('/settings/status?view=monitor');

    expect(await screen.findByText('Pull stalled deals from Close CRM')).toBeTruthy();
    const trace = await screen.findByTestId('monitor-trace');
    expect(trace.querySelector('.mon-hl')?.textContent).toBe("don't have access to Close CRM");
    expect(screen.queryByRole('button', { name: 'Fix task' })).toBeNull();

    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /People/ }));
    });
    expect(await screen.findByText('Slack')).toBeTruthy();

    await act(async () => {
      fireEvent.click(screen.getByText('Ana Sample'));
    });
    expect(await screen.findByRole('button', { name: 'Clear person filter' })).toBeTruthy();

    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Refusals/ }));
    });
    expect(await screen.findByText('soft:false_no_access')).toBeTruthy();
  });

  it('opens a trace under its row on a phone, and closes it on a second tap', async () => {
    routeReply = (url) => {
      const decoded = decodeURIComponent(url);
      if (decoded.startsWith('/api/v2/debug/activity/m1:sales')) return ok(DETAIL);
      if (decoded.startsWith('/api/v2/debug/activity')) return ok(ACTIVITY);
      return ok({});
    };
    document.documentElement.dataset.layout = 'cards';
    try {
      show();
      const row = (await screen.findByText('Pull stalled deals from Close CRM')).closest('button')!;
      expect(screen.queryByTestId('monitor-trace')).toBeNull();
      fireEvent.click(row);
      expect((await screen.findByTestId('monitor-trace')).previousElementSibling).toBe(row);
      fireEvent.click(row);
      await waitFor(() => expect(screen.queryByTestId('monitor-trace')).toBeNull());
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });
});
