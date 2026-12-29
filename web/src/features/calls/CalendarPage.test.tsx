import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, type AnyRouter } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { CalendarEvents, CalendarOccurrence } from '@/api/schema';
import { ActionsRoot, run } from '@/actions';
import './actions';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { CalendarPage } from './CalendarPage';
import { calendarSearch, parseDay, rangeOf } from './model';
import { eventsQuery, findEventsQuery, liveCallsQuery, meetingsQuery } from './queries';
import { loadCalendar } from './routing';
import { meetingAnswer } from './meetingFixture';

vi.mock('@/tico/dot', () => ({
  Dot: () => <span className="dot" />,
  CallBars: () => null,
  dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null },
}));

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false, staleTime: Infinity } });
});

const DAY = '2026-11-18';
const at = (h: number, m = 0) => new Date((parseDay(DAY) as Date).getTime() + (h * 60 + m) * 60_000).toISOString();
const occ = (p: Partial<CalendarOccurrence>): CalendarOccurrence => ({
  all_day: false,
  attendees: [],
  busy_only: false,
  calendar: { id: 'c1', name: 'Work', ref: 'cal:1', type: 'tico' },
  can: { edit: true, join: false },
  end: at(11),
  event_id: null,
  home: 'tico',
  kind: 'event',
  links: { attempt: null, automation: null, meeting: null, task: null, thread: null },
  meeting_url: null,
  occurrence_id: 'o1',
  open_url: null,
  recurring: false,
  response: null,
  start: at(10),
  status: 'confirmed',
  time_zone: null,
  title: 'Pricing review',
  ...p,
});
const events = (list: CalendarOccurrence[]): CalendarEvents => ({ calendars: [], errors: [], from: '', to: '', month_counts: [], occurrences: list });

function seed(view: 'day' | '3day' | 'week' | 'month', list: CalendarOccurrence[]) {
  const r = rangeOf(view, parseDay(DAY) as Date);
  queryClient.setQueryData(eventsQuery(r.from, r.to).queryKey, events(list));
}

function show(path: string): AnyRouter {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        <Outlet />
      </>
    ),
  });
  const cal = createRoute({ getParentRoute: () => root, path: '/calendar', validateSearch: calendarSearch, component: CalendarPage });
  const router = createRouter({ routeTree: root.addChildren([cal]), history: createMemoryHistory({ initialEntries: [path] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router as unknown as AnyRouter;
}

const fetches: string[] = [];
let refuse: () => void = () => {};
/** A removal sent and not yet answered. */
let removing = false;
beforeEach(() => {
  queryClient.clear();
  fetches.length = 0;
  removing = false;
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(liveCallsQuery.queryKey, { calls: [] });
  queryClient.setQueryData(meetingsQuery().queryKey, { meetings: [], count: 0, pending_count: 0 });
  // Anything not seeded answers empty; nothing leaves the test.
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    fetches.push(String(url));
    if (init?.method === 'DELETE') {
      removing = true;
      await new Promise<void>((r) => (refuse = r));
      return new Response(JSON.stringify({ error: { code: 'forbidden', detail: 'Only the organizer can remove it' } }), { status: 403, headers: { 'Content-Type': 'application/json' } });
    }
    return new Response(JSON.stringify(events([])), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => vi.unstubAllGlobals());

const FIND = 'Search events, people, agents or booking links';
const block = (title: string) =>
  screen.getAllByTitle(new RegExp(`^${title},`)).find((el) => el.classList.contains('ev') || el.classList.contains('mi')) as HTMLElement;

describe('Calendar', () => {
  it.each([true, false])('still picks people or Just Tico when the server reports Tico Meet available=%s', async (available) => {
    queryClient.setQueryData(['config'], { features: { tico_meet: available } });
    queryClient.setQueryData(['directory'], { actors: [{ id: 'human:ana', name: 'Ana', kind: 'person' }], byId: {} });
    seed('week', [occ({})]);
    show(`/calendar?view=week&date=${DAY}`);
    fireEvent.click(await screen.findByRole('button', { name: 'Start call' }));
    const picker = within(await screen.findByRole('dialog', { name: 'Start call' }));
    expect(picker.getByRole('checkbox', { name: 'Just Tico', checked: true })).toBeTruthy();
    fireEvent.click(picker.getByRole('checkbox', { name: 'Ana' }));
    expect(picker.getByRole('checkbox', { name: 'Ana', checked: true })).toBeTruthy();
    expect((picker.getByRole('button', { name: 'Start call' }) as HTMLButtonElement).disabled).toBe(!available);
    fireEvent.click(picker.getByRole('checkbox', { name: 'Just Tico', checked: false }));
    expect(picker.getByRole('checkbox', { name: 'Ana', checked: false })).toBeTruthy();
    expect(picker.getByRole('checkbox', { name: 'Just Tico', checked: true })).toBeTruthy();
    const go = picker.getByRole('button', { name: 'Call Tico' }) as HTMLButtonElement;
    expect(go.disabled).toBe(!available);
    if (!available) {
      expect(picker.getByText('Tico Meet is not set up on this server')).toBeTruthy();
      fireEvent.click(go);
      expect(fetches).not.toContain('/api/v2/assistant/info');
      expect(picker.getByRole('checkbox', { name: 'Just Tico', checked: true })).toBeTruthy();
    }
  });

  it('draws a week with its range, and an event links to its panel @s971 @s978', async () => {
    seed('week', [occ({})]);
    show(`/calendar?view=week&date=${DAY}`);
    await screen.findByText('Nov 15 to Nov 21');
    const ev = block('Pricing review');
    expect(ev.getAttribute('href')).toContain('panel=event%3Ao1');
    expect(ev.getAttribute('href')).toContain(`date=${DAY}`);
    expect(screen.getByLabelText('Next week').getAttribute('href')).toContain('date=2026-11-25');
  });

  it('keeps the grid, and its place in the day, while another week is read', async () => {
    seed('week', [occ({})]);
    show(`/calendar?view=week&date=${DAY}`);
    await waitFor(() => block('Pricing review'));
    const grid = document.querySelector('.cv-grid') as HTMLElement;
    let answer: () => void = () => {};
    vi.stubGlobal('fetch', async () => {
      await new Promise<void>((r) => (answer = r));
      return new Response(JSON.stringify(events([])), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    fireEvent.click(screen.getByLabelText('Next week'));
    await screen.findByText('Nov 22 to Nov 28');
    expect(document.querySelector('.cv-grid')).toBe(grid);
    expect(document.querySelector('.sk')).toBeNull();
    answer();
  });

  it('names whose calendar did not load', async () => {
    const r = rangeOf('week', parseDay(DAY) as Date);
    const read = (refs: string[]) => ({ ...events([]), errors: refs.map((ref) => ({ ref, error: 'refused' })) }) as unknown as CalendarEvents;
    queryClient.setQueryData(eventsQuery(r.from, r.to).queryKey, read(['Ana']));
    show(`/calendar?view=week&date=${DAY}`);
    expect(await screen.findByText("Calendar didn't load: Ana")).toBeTruthy();
    act(() => void queryClient.setQueryData(eventsQuery(r.from, r.to).queryKey, read(['Ana', 'Bo'])));
    expect(await screen.findByText("Calendars didn't load: Ana, Bo")).toBeTruthy();
  });

  it('opens the event beside the grid and closes it again @s983', async () => {
    seed('week', [occ({ recurring: true })]);
    const router = show(`/calendar?view=week&date=${DAY}`);
    fireEvent.click(await waitFor(() => block('Pricing review')));
    const panel = await screen.findByRole('complementary', { name: 'Pricing review' });
    expect(within(panel).getByText('Wed, Nov 18')).toBeTruthy();
    expect(within(panel).getByText('10:00 AM to 11:00 AM')).toBeTruthy();
    expect(router.state.location.search).toMatchObject({ panel: 'event:o1', view: 'week' });
    fireEvent.click(within(panel).getByRole('button', { name: /close/i }));
    await waitFor(() => expect(screen.queryByRole('complementary', { name: 'Pricing review' })).toBeNull());
    expect(router.state.location.search).not.toHaveProperty('panel');
  });

  it('switches views through the address @s979', async () => {
    seed('week', [occ({})]);
    seed('month', [occ({})]);
    const router = show(`/calendar?view=week&date=${DAY}`);
    await screen.findByText('Nov 15 to Nov 21');
    fireEvent.click(screen.getByRole('button', { name: 'Month' }));
    await screen.findByText('November 2026');
    expect(router.state.location.search).toMatchObject({ view: 'month', date: DAY });
    expect(block('Pricing review').classList.contains('mi')).toBe(true);
  });

  it('3 days stays an address, off the switch (s977 is not drawn): three columns, stepping by three', async () => {
    seed('3day', [occ({})]);
    const router = show(`/calendar?view=3day&date=${DAY}`);
    await screen.findByText('Nov 18 to Nov 20');
    expect(screen.queryByRole('button', { name: '3 days' })).toBeNull();
    expect([...document.querySelectorAll('.cv-dh .cv-day')].map((h) => h.textContent)).toEqual(['Wed18', 'Thu19', 'Fri20']);
    const next = screen.getByLabelText('Next 3 days');
    expect(next.getAttribute('href')).toContain('date=2026-11-21');
    fireEvent.click(next);
    await screen.findByText('Nov 21 to Nov 23');
    expect(router.state.location.search).toMatchObject({ view: '3day', date: '2026-11-21' });
  });

  it('Week keeps the ⋯: Log a meeting and Calendar settings', async () => {
    seed('week', [occ({})]);
    show(`/calendar?view=week&date=${DAY}`);
    const head = (await screen.findByRole('heading', { name: 'Calendar' })).closest('header') as HTMLElement;
    fireEvent.click(within(head).getByRole('button', { name: 'More' }));
    expect(await screen.findByRole('menuitem', { name: 'Log a meeting' })).toBeTruthy();
  });

  it('Tico can pick 3 days', async () => {
    seed('week', [occ({})]);
    seed('3day', [occ({})]);
    const router = show(`/calendar?view=week&date=${DAY}`);
    await screen.findByText('Nov 15 to Nov 21');
    expect(await run('calls.show', { view: '3day' }, { via: 'tico' })).toMatchObject({ ok: true });
    await screen.findByText('Nov 18 to Nov 20');
    expect(router.state.location.search).toMatchObject({ view: '3day', date: DAY });
  });

  it('an event of several days keeps them when its title changes', async () => {
    seed('week', [occ({ all_day: true, start: '2026-11-16', end: '2026-11-19', title: 'Trade fair' })]);
    const bodies: unknown[] = [];
    const quiet = fetch;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (init?.method === 'PATCH') bodies.push(JSON.parse(String(init.body)));
      return quiet(url, init);
    });
    show(`/calendar?view=week&date=${DAY}&panel=event%3Ao1`);
    const panel = within(await screen.findByRole('complementary', { name: 'Trade fair' }));
    fireEvent.click(panel.getByRole('button', { name: 'Change' }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Change event' }));
    fireEvent.change(dialog.getByRole('textbox', { name: 'Title' }), { target: { value: 'Light fair' } });
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(bodies).toEqual([expect.objectContaining({ title: 'Light fair', all_day: true, start: '2026-11-16', end: '2026-11-19' })]));
  });

  it('asks the server for exactly the range on screen', async () => {
    show(`/calendar?view=day&date=${DAY}`);
    await waitFor(() => expect(fetches.some((u) => u.includes('/api/v2/calendar/events'))).toBe(true));
    const r = rangeOf('day', parseDay(DAY) as Date);
    const u = new URL(fetches.find((x) => x.includes('/calendar/events')) as string, 'http://x');
    expect(u.searchParams.get('from')).toBe(r.from.toISOString());
    expect(u.searchParams.get('to')).toBe(r.to.toISOString());
  });

  it('List shows past meetings; its filter and search go to the server through the address @s980 @s973', async () => {
    queryClient.setQueryData(meetingsQuery().queryKey, {
      meetings: [meetingAnswer({ id: 'mt1', title: 'Weekly sync', review_state: 'live', started: at(9) })],
      count: 1,
      pending_count: 0,
    });
    const router = show('/calendar?view=list');
    expect(await screen.findByText('Weekly sync')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Filter calendars' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Pending' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ review: 'pending' }));
    await waitFor(() => expect(fetches.some((u) => u.endsWith('/api/v2/meetings?review=pending'))).toBe(true));
    fireEvent.change(screen.getByLabelText(FIND), { target: { value: 'sync' } });
    await waitFor(() => expect(router.state.location.search).toMatchObject({ q: 'sync', review: 'pending' }));
    await waitFor(() => expect(fetches.some((u) => u.endsWith('/api/v2/meetings?review=pending&q=sync'))).toBe(true));
    expect(fetches).not.toContain('/api/v2/calendar/search?q=sync');
  });

  it('opens an event found by search outside the default week and keeps it while a refused removal is out', async () => {
    const future = new Date(Date.now() + 14 * 86_400_000);
    const o = occ({ start: future.toISOString(), end: new Date(future.getTime() + 3_600_000).toISOString() });
    queryClient.setQueryData(meetingsQuery('live', 'pricing').queryKey, { meetings: [], count: 0, pending_count: 0 });
    queryClient.setQueryData(findEventsQuery('pricing').queryKey, { occurrences: [o], errors: [], partial: false });
    show('/calendar?view=list&q=pricing');
    fireEvent.click(await screen.findByRole('link', { name: 'Pricing review' }));
    const panel = await screen.findByRole('complementary', { name: 'Pricing review' });
    fireEvent.click(within(panel).getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(removing).toBe(true));
    expect(queryClient.getQueryData(findEventsQuery('pricing').queryKey)?.occurrences).toEqual([o]);
    refuse();
    expect(await screen.findByText('Only the organizer can remove it')).toBeTruthy();
    expect(screen.getByRole('complementary', { name: 'Pricing review' })).toBeTruthy();
    expect(queryClient.getQueryData(findEventsQuery('pricing').queryKey)?.occurrences).toEqual([o]);
    expect(fetches.some((u) => u.startsWith('/api/v2/calendar/events?'))).toBe(false);
  });

  it('preloads only the past-meeting feed for a pending search', async () => {
    loadCalendar(queryClient, { view: 'list', review: 'pending', q: 'garden' });
    await waitFor(() => expect(fetches).toEqual(['/api/v2/meetings?review=pending&q=garden']));
  });

  it('Shared with me reads review=shared, and says when nothing is shared', async () => {
    queryClient.setQueryData(meetingsQuery('shared').queryKey, { meetings: [], count: 0, pending_count: 0 });
    const router = show('/calendar?view=list');
    fireEvent.click(await screen.findByRole('button', { name: 'Filter calendars' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Shared with me' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ review: 'shared' }));
    expect(await screen.findByText('Nothing shared with you')).toBeTruthy();
    queryClient.setQueryData(meetingsQuery('shared').queryKey, {
      meetings: [meetingAnswer({ id: 'mt2', title: 'Garden plan', review_state: 'live', started: at(9) })],
      count: 1,
      pending_count: 0,
    });
    expect(await screen.findByText('Garden plan')).toBeTruthy();
  });

  it('an event being removed stays until the server answers, and stays with the reason when it refuses', async () => {
    seed('week', [occ({})]);
    show(`/calendar?view=week&date=${DAY}&panel=event%3Ao1`);
    const panel = await screen.findByRole('complementary', { name: 'Pricing review' });
    fireEvent.click(within(panel).getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove' }));
    const ask = await screen.findByRole('alertdialog');
    fireEvent.click(within(ask).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(removing).toBe(true));
    expect(block('Pricing review')).toBeTruthy();
    refuse();
    const reason = await screen.findByText('Only the organizer can remove it');
    expect(reason.parentElement?.textContent).toBe("Couldn't save: Only the organizer can remove it");
  });
});

describe('Calendar on a phone', () => {
  beforeEach(() => {
    document.documentElement.dataset.layout = 'cards';
  });
  afterEach(() => {
    delete document.documentElement.dataset.layout;
  });

  it('keeps one bar: the views and Share are in the ⋯, calling and adding stay out', async () => {
    queryClient.setQueryData(['config'], { features: { tico_meet: false } });
    seed('week', [occ({})]);
    seed('month', [occ({})]);
    const router = show(`/calendar?view=week&date=${DAY}`);
    const head = (await screen.findByRole('heading', { name: 'Calendar' })).closest('header') as HTMLElement;
    expect(within(head).getByRole('button', { name: 'Nov 15 to 21' })).toBeTruthy();
    expect(within(head).getByRole('button', { name: 'Add event' })).toBeTruthy();
    fireEvent.click(within(head).getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Month' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ view: 'month' }));
    fireEvent.click(within(head).getByRole('button', { name: 'Start call' }));
    const picker = within(await screen.findByRole('dialog', { name: 'Start call' }));
    expect(picker.getByText('Tico Meet is not set up on this server')).toBeTruthy();
    expect((picker.getByRole('button', { name: 'Call Tico' }) as HTMLButtonElement).disabled).toBe(true);
  });
});
