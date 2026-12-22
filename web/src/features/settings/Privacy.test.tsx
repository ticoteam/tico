import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { queryClient } from '@/data';
import { Privacy } from './Privacy';
import { usageCountQuery } from './queries';

vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

/* Settings › General › Privacy: what leaves this server is only ever the owner's own choice, and shown as it is. */

const COUNT = { enabled: true, off_by: '', install_id: '11111111-aaaa-4bbb-8ccc-000000000001', notice: 'dismissed' };
const IDEAS = { share_stats_for_suggestions: false, report_suggestion_outcomes: true, available: true };
let count: typeof COUNT | null;
let ideas: typeof IDEAS | null;
let sent: { method: string; url: string; body: unknown }[];

const show = () => {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        <Privacy />
      </>
    ),
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) }) as never} />
    </QueryClientProvider>,
  );
};
const toggle = (name: string | RegExp) => screen.findByRole('switch', { name });
const isOn = (el: HTMLElement) => el.getAttribute('aria-checked') === 'true';

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['config'], { company_name: 'Acme', hosted: '' });
  count = { ...COUNT };
  ideas = { ...IDEAS };
  sent = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
    if (method !== 'GET') sent.push({ method, url, body });
    if (url.includes('/system/suggestions')) {
      if (method === 'PUT') Object.assign(ideas!, body);
      return ideas ? Response.json(ideas) : Response.json({ error: { code: 'forbidden', detail: 'No.' } }, { status: 403 });
    }
    if (!url.includes('/system/usage-count')) return Response.json({});
    if (url.endsWith('/reset')) count!.install_id = '22222222-aaaa-4bbb-8ccc-000000000002';
    else if (url.endsWith('/notice')) count!.notice = 'dismissed';
    else if (method === 'PUT') Object.assign(count!, body, { off_by: body?.enabled ? '' : 'setting' });
    return count ? Response.json(count) : Response.json({ error: { code: 'forbidden', detail: 'No.' } }, { status: 403 });
  });
});
afterEach(() => {
  vi.unstubAllGlobals();
  queryClient.clear();
});

describe('Settings › General › Privacy', () => {
  it('turns the install count off and back on', async () => {
    show();
    const count = await toggle('Help count active installs');
    expect(isOn(count)).toBe(true);
    fireEvent.click(count);
    await waitFor(() => expect(sent.map((s) => s.body)).toEqual([{ enabled: false }]));
    expect(isOn(count)).toBe(false);
    // off by this switch is not held off: it goes back on here
    fireEvent.click(count);
    await waitFor(() => expect(sent.map((s) => s.body)).toEqual([{ enabled: false }, { enabled: true }]));
    expect(sent.every((s) => s.method === 'PUT' && s.url === '/api/v2/system/usage-count')).toBe(true);
  });

  it.each(['TICO_TELEMETRY', 'DO_NOT_TRACK', 'TICO_UPDATE_CHECK'])('held off by %s, the switch says so and sends nothing', async (off_by) => {
    count = { ...COUNT, enabled: false, off_by };
    show();
    const held = await toggle('Help count active installs');
    expect(isOn(held)).toBe(false);
    expect(screen.getByText(new RegExp(off_by))).toBeTruthy();
    fireEvent.click(held);
    expect(sent).toEqual([]);
  });

  it('a new install ID is made only once confirmed, and replaces the one shown', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Reset ID' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Cancel' }));
    expect(sent).toEqual([]);
    fireEvent.click(screen.getByRole('button', { name: 'Reset ID' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Reset ID' }));
    expect(await screen.findByText(/^22222222-/)).toBeTruthy();
    expect(sent.map((s) => s.url)).toEqual(['/api/v2/system/usage-count/reset']);
    expect(screen.queryByText(/^11111111-/)).toBeNull();
  });

  it('shares counts for suggestions only after the owner agrees, and stops at once', async () => {
    show();
    const share = await toggle('Share stats for suggestions');
    expect(screen.queryByRole('switch', { name: 'Report suggestion outcomes' })).toBeNull();
    fireEvent.click(share);
    const dialog = await screen.findByRole('alertdialog');
    expect(sent).toEqual([]);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Share' }));
    await waitFor(() => expect(sent.map((s) => s.body)).toEqual([{ share_stats_for_suggestions: true }]));
    expect(await toggle('Report suggestion outcomes')).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    fireEvent.click(await toggle('Share stats for suggestions'));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ share_stats_for_suggestions: false }));
  });

  it('offers no sharing where Tico Gateway cannot take it', async () => {
    ideas = { ...IDEAS, available: false };
    show();
    await toggle('Help count active installs');
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(screen.queryByRole('switch', { name: 'Share stats for suggestions' })).toBeNull();
  });

  it('asks a self-run owner once before anything is counted, and never one Tico hosts', async () => {
    count = { ...COUNT, notice: '' };
    const { unmount } = show();
    fireEvent.click(await screen.findByRole('button', { name: 'OK' }));
    await waitFor(() => expect(sent).toEqual([{ method: 'POST', url: '/api/v2/system/usage-count/notice', body: { state: 'dismissed' } }]));
    expect(screen.queryByRole('button', { name: 'OK' })).toBeNull();
    unmount();
    count = { ...COUNT, notice: '' };
    queryClient.clear();
    queryClient.setQueryData(['config'], { company_name: 'Acme', hosted: 'invited' });
    show();
    await toggle('Help count active installs');
    expect(screen.queryByRole('button', { name: 'OK' })).toBeNull();
  });

  it('draws nothing for a person the server refuses', async () => {
    count = null;
    const { container } = show();
    await waitFor(() => expect(queryClient.getQueryState(usageCountQuery.queryKey)?.status).toBe('error'));
    expect(container.textContent).toBe('');
  });
});
