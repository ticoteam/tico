import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { LimitsBody } from './LimitsPage';
import type { LimitsCatalog } from './queries';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

function catalogFixture(overrides: Partial<LimitsCatalog> = {}): LimitsCatalog {
  return {
    scope: { kind: 'company', id: '', label: 'Company' },
    scopes: {
      teams: [{ id: 'eng', name: 'Engineering' }],
      agents: [{ slug: 'ada', name: 'Ada', own_count: 1 }],
    },
    active: [
      {
        id: 'runaway:ada',
        kind: 'runaway',
        subject_kind: 'bot',
        subject_id: 'ada',
        subject_name: 'Ada',
        sentence: 'Ada stopped — 300 runs in the last hour',
        detail: 'Stopped for review. Queued work is kept until released.',
        action_label: 'Release incident',
        action_kind: 'release_runaway',
        can_act: true,
        target: 'runaway_bot',
        scope_id: 'ada',
        period: 'hour',
        href: null,
      },
      {
        id: 'finance:ops',
        kind: 'finance',
        subject_kind: 'bot',
        subject_id: 'ops',
        subject_name: 'Ops',
        sentence: 'Ops paused by a Finance budget',
        detail: 'Managed in Finance.',
        action_label: null,
        action_kind: 'none',
        can_act: false,
        target: null,
        scope_id: 'ops',
        period: null,
        href: null,
      },
    ],
    money: {
      rows: [
        {
          id: 'ai.agent_default',
          target: 'ai_default',
          scope_id: 'company',
          title: 'AI runs, each agent by default',
          subtitle: 'Applied to every agent without its own cap',
          summary: '$50 a month',
          window_label: 'UTC month',
          behavior: 'pauses new runs',
          cap_usd: 50,
          spent_usd: null,
          percent: null,
          origin: 'company',
          overrides_count: 1,
          can_edit: true,
          redacted: false,
          supported_periods: ['monthly', 'daily'],
          periods: [
            { period: 'monthly', label: 'Month', reset_label: 'UTC month', cap_usd: 50, spent_usd: 0, origin: 'company' },
            { period: 'daily', label: 'Day', reset_label: 'UTC day', cap_usd: null, spent_usd: 0, origin: 'company' },
          ],
          href: null,
        },
      ],
      count_subscription: true,
      can_toggle_subscription: true,
    },
    pace: {
      rows: [
        {
          id: 'task.auto_run',
          enforcer_id: 'task.auto_run',
          title: 'Automatic task runs',
          subtitle: 'On any one task',
          summary: '2 a min, 8 an hour, 30 a day, 100 a week',
          window_label: 'Sliding window',
          behavior: 'waits',
          behavior_label: 'waits',
          can_edit: true,
          target: 'pace_override',
          action: 'task.auto_run',
          scope_id: 'company',
          origin: 'default',
          windows: [
            { window: 'min', label: 'Minute', ceiling: 2, default_ceiling: 2, origin: 'default', revision: 0 },
            { window: 'hr', label: 'Hour', ceiling: 8, default_ceiling: 8, origin: 'default', revision: 0 },
          ],
        },
        {
          id: 'task_caps',
          enforcer_id: 'task_caps',
          title: 'Tasks sent to a manager',
          subtitle: 'Per sender-to-manager pair',
          summary: '1 pair cap',
          window_label: 'Team-local day',
          behavior: 'says_no',
          behavior_label: 'says no',
          can_edit: true,
          target: 'task_cap',
          pairs: [
            {
              sender: 'bot:ada',
              sender_name: 'Ada',
              receiver: 'human:ana',
              receiver_name: 'Ana',
              per_day: 0,
              used_today: 0,
              can_edit: true,
            },
          ],
        },
      ],
    },
    safety: {
      turns_per_hour: 300,
      turns_per_day: 2500,
      own_hour: null,
      own_day: null,
      team_hour: 300,
      team_day: 2500,
      origin_hour: 'company',
      origin_day: 'company',
      runs_hour: null,
      runs_day: null,
      held: false,
      held_sentence: null,
      revision: null,
      can_edit: true,
      can_release: false,
      routine_summary: 'Routines stop on their own after 500 runs in 10 minutes, or 120 spread across 20 minutes.',
    },
    set_elsewhere: [{ label: 'Computers', detail: 'runs at once on each computer', href: '/settings/computers' }],
    person_rule:
      'Your own typed words pass Pace limits and the runaway guard, and still count — except a task cap someone set on what you send a person. Money limits and Company pause stop everyone.',
    ...overrides,
  };
}

let sent: { url: string; method: string; body: unknown }[] = [];

function show(node: ReactNode, at = '/limits') {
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

beforeEach(() => {
  sent = [];
  queryClient.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('LimitsBody (Access & Budgets › Budgets)', () => {
  it('renders Stopped right now, Spending, Pace, Safety net, and releases a runaway hold via /api/v2/limits/release', async () => {
    let served = catalogFixture();
    const quiet = catalogFixture({ active: [] });
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
      if (method !== 'GET') sent.push({ url: String(url), method, body });
      if (String(url).includes('/api/v2/limits/release')) {
        served = quiet;
        return new Response(JSON.stringify({ bot: 'ada', released: true, catalog: quiet }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (String(url).includes('/api/v2/limits')) {
        return new Response(JSON.stringify(served), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    show(<LimitsBody search={{}} onSearch={() => {}} />);
    expect(await screen.findByText('Ada stopped — 300 runs in the last hour')).toBeTruthy();
    expect(screen.getByText('Ops paused by a Finance budget')).toBeTruthy();
    expect(screen.getByText('AI runs, each agent by default')).toBeTruthy();
    expect(screen.getByText('Automatic task runs')).toBeTruthy();
    expect(screen.getByText(/— Blocked/)).toBeTruthy();
    for (const name of ['Stopped right now', 'Spending', 'Pace', 'Safety net']) expect(screen.getByRole('region', { name })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Release incident' }));
    await waitFor(() => expect(sent.some((s) => s.url.includes('/api/v2/limits/release') && s.method === 'POST')).toBe(true));
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Stopped right now' })).toBeNull());
  });

  it('keeps the scope in reach while another scope is read, and never shows the last one’s budgets under it', async () => {
    let answer!: () => void;
    const held = new Promise<void>((resolve) => { answer = resolve; });
    vi.stubGlobal('fetch', async (url: string) => {
      const team = String(url).includes('scope=team');
      if (team) await held;
      return new Response(JSON.stringify(catalogFixture(team ? { active: [], scope: { kind: 'team', id: 'eng', label: 'Engineering' } } : {})), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });
    function Budgets() {
      const [search, setSearch] = useState<{ scope?: string }>({});
      return <LimitsBody search={search} onSearch={setSearch} />;
    }
    show(<Budgets />);
    await screen.findByText('Ada stopped — 300 runs in the last hour');
    const scope = screen.getByRole('combobox', { name: 'Showing' });
    fireEvent.click(scope);
    fireEvent.click(await screen.findByRole('option', { name: 'Team: Engineering' }));
    await waitFor(() => expect(scope.textContent).toContain('Team: Engineering'));
    expect(screen.queryByRole('region', { name: 'Spending' })).toBeNull();
    answer();
    expect(await screen.findByRole('region', { name: 'Spending' })).toBeTruthy();
    expect(scope.isConnected).toBe(true);
  });

  it('opens the 3-field drawer and warns when typing 0 instead of using the No limit toggle', async () => {
    const data = catalogFixture({ active: [] });
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
      if (method !== 'GET') sent.push({ url: String(url), method, body });
      if (String(url).includes('/api/v2/limits')) {
        return new Response(JSON.stringify(data), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    show(<LimitsBody search={{}} onSearch={() => {}} />);
    expect(await screen.findByText('AI runs, each agent by default')).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Stopped right now' })).toBeNull();

    fireEvent.click(screen.getAllByRole('button', { name: 'Change' })[0]!);
    const input = await screen.findByLabelText('Dollars per month');
    fireEvent.change(input, { target: { value: '0' } });
    expect(await screen.findByText('Use No limit instead')).toBeTruthy();

    fireEvent.change(input, { target: { value: '80' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.some((s) => s.url.includes('/api/v2/limits') && s.method === 'PATCH')).toBe(true));
  });

  it('consumes ?period=daily deep-link to open the authorized editor and handles Safety net release errors', async () => {
    const data = catalogFixture({
      scope: { kind: 'bot', id: 'ada', label: 'Ada' },
      active: [],
      money: {
        rows: [
          {
            id: 'ai.agent:ada',
            target: 'ai_agent',
            scope_id: 'ada',
            title: 'AI runs, Ada',
            subtitle: 'Own cap',
            summary: '$50 a month',
            window_label: 'UTC month',
            behavior: 'pauses new runs',
            cap_usd: 50,
            spent_usd: 12,
            percent: 24,
            origin: 'own',
            overrides_count: 0,
            can_edit: true,
            redacted: false,
            supported_periods: ['monthly', 'daily'],
            periods: [
              { period: 'monthly', label: 'Month', reset_label: 'UTC month', cap_usd: 50, spent_usd: 12, origin: 'own' },
              { period: 'daily', label: 'Day', reset_label: 'UTC day', cap_usd: 10, spent_usd: 2, origin: 'own' },
            ],
            href: null,
          },
        ],
        count_subscription: true,
        can_toggle_subscription: true,
      },
      safety: {
        ...catalogFixture().safety,
        held: true,
        can_release: true,
      },
    });
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (String(url).includes('/api/v2/limits/release') && init?.method === 'POST') {
        return new Response(
          JSON.stringify({ error: { code: 'forbidden', detail: 'Only an owner or an admin may release this hold' } }),
          {
            status: 403,
            headers: { 'Content-Type': 'application/json' },
          },
        );
      }
      if (String(url).includes('/api/v2/limits')) {
        return new Response(JSON.stringify(data), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    show(<LimitsBody search={{ scope: 'bot:ada', period: 'daily' }} onSearch={() => {}} />);
    // Deep link ?period=daily automatically opens the drawer on the Day window.
    expect(await screen.findByLabelText('Dollars per day')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    // Safety net release error displays the server detail in a failure toast instead of unhandled rejection.
    fireEvent.click(screen.getByRole('button', { name: 'Release incident' }));
    expect(await screen.findByText('Only an owner or an admin may release this hold')).toBeTruthy();
  });

  it('opens the Pace override drawer, warns on 0, and saves via pace_override', async () => {
    const data = catalogFixture({ active: [] });
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined;
      if (method !== 'GET') sent.push({ url: String(url), method, body });
      if (String(url).includes('/api/v2/limits')) {
        return new Response(JSON.stringify(data), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    show(<LimitsBody search={{}} onSearch={() => {}} />);
    expect(await screen.findByText('Automatic task runs')).toBeTruthy();
    // Second Change button is Automatic task runs (first is AI runs default).
    fireEvent.click(screen.getAllByRole('button', { name: 'Change' })[1]!);
    const input = await screen.findByLabelText('Maximum per minute');
    fireEvent.change(input, { target: { value: '0' } });
    expect(await screen.findByText('Use No limit instead')).toBeTruthy();

    fireEvent.change(input, { target: { value: '5' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(
        sent.some(
          (s) =>
            s.method === 'PATCH' &&
            (s.body as Record<string, unknown>)?.target === 'pace_override' &&
            (s.body as Record<string, unknown>)?.action === 'task.auto_run' &&
            (s.body as Record<string, unknown>)?.count === 5,
        ),
      ).toBe(true),
    );
  });
});
