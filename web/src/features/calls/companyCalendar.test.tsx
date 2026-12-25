// Several calendars at once: picking them, what the address keeps, adding from a slot, sharing links, their rules and hours.
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider, type AnyRouter } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { CalendarOccurrence } from '@/api/schema';
import { ActionsRoot } from '@/actions';
import './actions';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { CalendarPage } from './CalendarPage';
import { calendarSearch, parseDay } from './model';
import { liveCallsQuery, meetingsQuery } from './queries';
import { questionId } from './RulesPanel';

vi.mock('@/tico/dot', () => ({
  Dot: () => <span className="dot" />,
  CallBars: () => null,
  dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null },
}));

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false, staleTime: Infinity } });
});

const DAY = '2026-11-18';
const FIND = 'Search events, people, agents or booking links';
const at = (h: number) => new Date((parseDay(DAY) as Date).getTime() + h * 3_600_000).toISOString();
const occ = (who: string, p: Partial<CalendarOccurrence>): CalendarOccurrence => ({
  all_day: false,
  attendees: [],
  busy_only: false,
  calendar: { id: who, name: who, ref: who, type: 'human' },
  can: { edit: false, join: false },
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
  title: 'Planning',
  ...p,
});
const EVENTS: CalendarOccurrence[] = [
  occ('human:me', { occurrence_id: 'me:1', event_id: 'e1', title: 'Standup' }),
  occ('human:ana', { occurrence_id: 'ana:1', event_id: 'e1', title: 'Standup' }),
  occ('human:ana', { occurrence_id: 'ana:2', event_id: 'e2', title: 'Site visit' }),
  occ('human:ana', { occurrence_id: 'ana:3', event_id: 'e3', title: 'Demo call' }),
  occ('bot:scout', { occurrence_id: 'run:1', kind: 'run', title: 'Lead check' }),
];
const actor = (id: string, name: string, kind: 'person' | 'agent', team = '') => ({ id, name, kind, team });
const ACTORS = [actor('human:me', 'Max Lee', 'person', 'Sales'), actor('human:ana', 'Ana Rivera', 'person', 'Sales'), actor('bot:scout', 'Scout', 'agent', 'Research')];
const person = (id: string, name: string, mine: boolean) => ({
  ref: id, name, type: 'human', can_write: mine, can_set_hours: mine, work_starts: '09:00', work_ends: '17:00', work_days: 'mon,tue,wed,thu,fri', time_zone: 'America/New_York',
});
const ana = { id: 'human:ana', name: 'Ana Rivera' };
const me = { id: 'human:me', name: 'Max Lee' };
const link = (id: string, slug: string | null, hosts: unknown[], url: string | null) => ({ id, slug, title: `${id} intro`, url, minutes: 30, step: 15, hours: null, hosts, can_edit: true });
const NO_REMINDERS = { email_minutes_before: [], sms_minutes_before: [] };
const endpoint = (p: Record<string, unknown> = {}) => ({
  id: 'team', slug: 'team-intro', title: 'team intro', booking_url: 'https://book.acme.example/team', archived_at: null, can_manage: true, can_edit: true, hosts: [me, ana], rules: 'Only installers.',
  policy: { minutes: 30, step: 15, buffer: 15, min_notice_minutes: 120, per_person: 1, hours: null, add_meet: true, reminders: NO_REMINDERS, questions: [{ id: 'units', label: 'How many units?', required: true, choices: null, max: 500 }] },
  ...p,
});

let sent: { method: string; url: string; body: unknown }[] = [];
let reads: URL[] = [];
let endpoints: unknown[] = [];
let cals: unknown[] = [];
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

beforeEach(() => {
  queryClient.clear();
  localStorage.clear();
  sent = [];
  reads = [];
  endpoints = [endpoint()];
  cals = [person('human:me', 'Max Lee', true), person('human:ana', 'Ana Rivera', false)];
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId: Object.fromEntries(ACTORS.map((a) => [a.id, a])) });
  queryClient.setQueryData(liveCallsQuery.queryKey, { calls: [] });
  queryClient.setQueryData(meetingsQuery().queryKey, { meetings: [], count: 0, pending_count: 0 });
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const u = new URL(String(url), 'http://x');
    const method = init?.method ?? 'GET';
    if (method !== 'GET') {
      const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as unknown) : null;
      sent.push({ method, url: decodeURIComponent(u.pathname), body });
      return json(u.pathname.includes('/availability/') ? endpoint() : {});
    }
    reads.push(u);
    if (u.pathname.endsWith('/calendar/events')) {
      const who = u.searchParams.get('who')?.split(',') ?? ['human:me'];
      return json({ calendars: [], errors: [], from: '', to: '', month_counts: [], occurrences: EVENTS.filter((o) => who.includes(o.calendar.ref ?? '')) });
    }
    if (u.pathname.endsWith('/calendar/calendars')) return json({ calendars: cals });
    if (u.pathname.endsWith('/calendar/search')) return json({ occurrences: [], errors: [], partial: false });
    if (u.pathname.endsWith('/availability/links'))
      return json({ links: [link('mine', 'mine-intro', [me], 'https://book.acme.example/me'), link('team', 'team-intro', [me, ana], 'https://book.acme.example/team'), link('ana', null, [ana], 'https://book.acme.example/ana')] });
    if (u.pathname.endsWith('/bookings')) return json({ bookings: [{ id: 'b1', event_id: 'e3' }] });
    if (u.pathname.endsWith('/v2/availability')) return json({ endpoints });
    return json({});
  });
});
afterEach(() => vi.unstubAllGlobals());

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
const WEEK = `/calendar?view=week&date=${DAY}`;
const drawn = () => [...document.querySelectorAll<HTMLElement>('a.ev:not(.ev-more)')].map((e) => e.title.split(',')[0]);
const asked = (path: string) => reads.filter((u) => u.pathname.endsWith(path));

describe('whose calendars show', () => {
  it('is yours alone to begin with, then anyone’s laid over it, an event you share drawn once', async () => {
    const router = show(WEEK);
    await waitFor(() => expect(drawn()).toEqual(['Standup']));
    expect(asked('/calendar/events').every((u) => !u.searchParams.has('who'))).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: 'Filter calendars' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /^Ana Rivera/ }));
    await waitFor(() => expect(drawn().sort()).toEqual(['Demo call', 'Site visit', 'Standup']));
    expect(router.state.location.search).toMatchObject({ who: 'human:me,human:ana' });
    expect(screen.getByTitle(/^Standup,/).title).toContain('(Max Lee, Ana Rivera)');
    expect(screen.getByRole('button', { name: 'Filter calendars, 2 active' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'My calendar' }));
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty('who'));
  });

  it('Bots and Everyone stay words in the address, so who joins later is in them', async () => {
    const router = show(WEEK);
    fireEvent.click(await screen.findByRole('button', { name: 'Filter calendars' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Agents' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ who: 'bots' }));
    await waitFor(() => expect(drawn()).toEqual(['Lead check']));
    fireEvent.click(screen.getByRole('button', { name: 'Everyone' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ who: 'all' }));
    await waitFor(() => expect(drawn()).toHaveLength(4));
  });

  it('a booking link shows what was booked through it and nothing else of its hosts', async () => {
    show(`${WEEK}&who=link:team`);
    await waitFor(() => expect(drawn()).toEqual(['Demo call']));
  });

  it('with none picked says so and offers yours', async () => {
    const router = show(`${WEEK}&who=none`);
    expect(await screen.findByText('No calendars selected.')).toBeTruthy();
    expect(asked('/calendar/events')).toEqual([]);
    fireEvent.click(screen.getByRole('button', { name: 'My calendar' }));
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty('who'));
  });

  it('a kind of event turned off is not drawn, and is counted on the button', async () => {
    show(`${WEEK}&who=all&off=run`);
    await waitFor(() => expect(drawn().length).toBeGreaterThan(0));
    expect(drawn()).not.toContain('Lead check');
    expect(screen.getByRole('button', { name: 'Filter calendars, 4 active' })).toBeTruthy();
  });
});

describe('the search in the bar', () => {
  it('finds people and links by name; Enter takes the first', async () => {
    const router = show(WEEK);
    await waitFor(() => expect(drawn()).toEqual(['Standup']));
    const box = screen.getByLabelText(FIND);
    fireEvent.focus(box);
    fireEvent.change(box, { target: { value: 'ana' } });
    const found = within(await screen.findByRole('group', { name: 'Search results' }));
    await waitFor(() => expect(found.getAllByText(/Copy link/)).toHaveLength(2));
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(router.state.location.search).toMatchObject({ who: 'human:me,human:ana' }));
  });

  it('asks about every calendar that shows, however many', async () => {
    const many = Array.from({ length: 45 }, (_, i) => actor(`bot:b${i}`, `Agent ${i}`, 'agent'));
    const all = [...ACTORS, ...many];
    queryClient.setQueryData(['directory'], { actors: all, byId: Object.fromEntries(all.map((a) => [a.id, a])) });
    show(`${WEEK}&who=all`);
    const box = await screen.findByLabelText(FIND);
    fireEvent.change(box, { target: { value: 'visit' } });
    await waitFor(() => expect(asked('/calendar/search').length).toBe(3));
    const who = asked('/calendar/search').flatMap((u) => (u.searchParams.get('who') ?? '').split(','));
    expect(new Set(who).size).toBe(all.length);
  });
});

describe('List’s search', () => {
  it('keeps what is typed while the address catches up', async () => {
    const router = show('/calendar?view=list');
    const box = (await screen.findByLabelText(FIND)) as HTMLInputElement;
    const navigate = router.navigate.bind(router);
    const held: (() => void)[] = [];
    router.navigate = ((to: Parameters<typeof navigate>[0]) => new Promise<void>((done) => held.push(() => void navigate(to).then(done)))) as typeof router.navigate;
    fireEvent.change(box, { target: { value: 'vis' } });
    await waitFor(() => expect(held).toHaveLength(1));
    expect(box.value).toBe('vis');
    fireEvent.change(box, { target: { value: 'visit' } });
    act(() => held[0]?.());
    await waitFor(() => expect(router.state.location.search).toMatchObject({ q: 'vis' }));
    expect(box.value).toBe('visit');
  });
});

describe('adding an event', () => {
  const slot = (label: RegExp) => screen.getByRole('button', { name: label });

  it('a pressed slot starts there, on your calendar', async () => {
    show(WEEK);
    await waitFor(() => expect(drawn()).toEqual(['Standup']));
    fireEvent.click(slot(/Add an event on Thu, Nov 19 at a time/), { clientY: 48 * 14.6 });
    const dialog = within(await screen.findByRole('dialog', { name: 'Add event' }));
    expect(dialog.getByRole('combobox', { name: 'Calendar' }).textContent).toContain('My calendar');
    fireEvent.change(dialog.getByRole('textbox', { name: 'Title' }), { target: { value: 'Walk the site' } });
    fireEvent.click(dialog.getByRole('button', { name: 'Add event' }));
    await waitFor(() => expect(sent.some((s) => s.url.endsWith('/calendar/events'))).toBe(true));
    const start = new Date((parseDay('2026-11-19') as Date).getTime() + 14.5 * 3_600_000).toISOString();
    expect(sent.find((s) => s.url.endsWith('/calendar/events'))?.body).toMatchObject({ title: 'Walk the site', start });
  });

  it('from a teammate’s column invites them, since only they write their own calendar', async () => {
    show(`/calendar?view=day&date=${DAY}&who=human:me,human:ana`);
    await waitFor(() => expect(drawn().length).toBe(4));
    fireEvent.click(screen.getByRole('button', { name: 'Add an event on Wed, Nov 18, Ana Rivera' }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Add event' }));
    expect(dialog.getByRole('button', { name: 'Remove Ana Rivera' })).toBeTruthy();
    expect(dialog.getByRole('combobox', { name: 'Calendar' }).textContent).toContain('My calendar');
  });
});

describe('booking links', () => {
  it('are grouped, searched and copied; Rules only where you manage the link', async () => {
    const copied: string[] = [];
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async (t: string) => void copied.push(t) } });
    const router = show(WEEK);
    fireEvent.click(await screen.findByRole('button', { name: 'Share booking links' }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Share booking links' }));
    const group = async (name: string) => within(await dialog.findByRole('region', { name }));
    expect((await group('Your links')).getByText('mine intro')).toBeTruthy();
    expect((await group('Company & team links')).getByText('team intro')).toBeTruthy();
    expect((await group('People')).getByText('ana intro')).toBeTruthy();
    expect(dialog.queryByRole('button', { name: 'Rules for ana intro' })).toBeNull();
    fireEvent.click(dialog.getByRole('button', { name: 'Copy link for ana intro' }));
    expect(await dialog.findByText('Copied!')).toBeTruthy();
    expect(copied).toEqual(['https://book.acme.example/ana']);
    fireEvent.change(dialog.getByLabelText('Search people and links'), { target: { value: 'team' } });
    expect(dialog.queryByRole('region', { name: 'People' })).toBeNull();
    fireEvent.click(dialog.getByRole('button', { name: 'Rules for team intro' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ panel: 'rules:team-intro' }));
    expect(await screen.findByRole('complementary', { name: 'Booking link rules' })).toBeTruthy();
  });
});

describe('a link’s rules', () => {
  const open = async () => {
    show(`${WEEK}&panel=rules:team-intro`);
    const panel = within(await screen.findByRole('complementary', { name: 'Booking link rules' }));
    await panel.findByRole('textbox', { name: 'Rules, in plain English' });
    return panel;
  };
  const changes = () => sent.filter((s) => s.method === 'PATCH');

  it('saves each field on its own, so one change never sends back the others as they were', async () => {
    const panel = await open();
    const rules = panel.getByRole('textbox', { name: 'Rules, in plain English' });
    fireEvent.change(rules, { target: { value: 'Turn away vendors.' } });
    fireEvent.blur(rules);
    await waitFor(() => expect(changes()).toHaveLength(1));
    expect(changes()[0]).toEqual({ method: 'PATCH', url: '/api/v2/availability/team-intro', body: { rules: 'Turn away vendors.' } });
    fireEvent.click(panel.getByRole('switch', { name: 'Takes bookings' }));
    await waitFor(() => expect(changes()).toHaveLength(2));
    expect(changes()[1]?.body).toEqual({ archived: true });
    fireEvent.click(panel.getByRole('button', { name: 'Take Ana Rivera off' }));
    await waitFor(() => expect(changes()).toHaveLength(3));
    expect(changes()[2]?.body).toEqual({ hosts: ['human:me'] });
  });

  it('keeps the rules as typed when the server refuses them', async () => {
    const server = fetch;
    let refuse = () => {};
    const late = new Promise<void>((done) => (refuse = done));
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      const answer = await server(url, init);
      if (init?.method !== 'PATCH') return answer;
      await late;
      return new Response(JSON.stringify({ error: { code: 'validation', detail: 'Rules are closed today', retryable: false } }), { status: 422, headers: { 'Content-Type': 'application/json' } });
    });
    const panel = await open();
    const field = () => panel.getByRole('textbox', { name: 'Rules, in plain English' }) as HTMLTextAreaElement;
    const box = field();
    fireEvent.change(box, { target: { value: 'A long new rule.' } });
    fireEvent.blur(box);
    await waitFor(() => expect(changes()).toHaveLength(1));
    refuse();
    expect(await screen.findByText(/Rules are closed today/)).toBeTruthy();
    // A field built again from the saved rules would lose the words.
    expect(field()).toBe(box);
    expect(box.value).toBe('A long new rule.');
  });

  it('leaves answers with a comma in them as they are until they are changed', async () => {
    const asked = { id: 'city', label: 'Which city?', required: false, choices: ['Austin, TX', 'Other'], max: 500 };
    endpoints = [endpoint({ policy: { minutes: 30, step: 15, buffer: 15, min_notice_minutes: 120, per_person: 1, hours: null, add_meet: true, reminders: NO_REMINDERS, questions: [asked] } })];
    const panel = await open();
    const box = panel.getByRole('textbox', { name: 'Answers to Which city?' }) as HTMLInputElement;
    fireEvent.focus(box);
    fireEvent.blur(box);
    fireEvent.change(box, { target: { value: `${box.value}; Waco, TX` } });
    fireEvent.blur(box);
    await waitFor(() => expect(changes().map((c) => c.body)).toEqual([{ policy: { questions: [{ ...asked, choices: ['Austin, TX', 'Other', 'Waco, TX'] }] } }]));
  });

  it('lets the owner of a link who is no admin change its times and nothing else', async () => {
    endpoints = [endpoint({ can_edit: false })];
    const panel = await open();
    for (const name of ['Length', 'Starts every', 'Shortest notice', 'Time between meetings']) expect((panel.getByRole('combobox', { name }) as HTMLButtonElement).disabled).toBe(false);
    expect((panel.getByRole('combobox', { name: 'Upcoming bookings per person' }) as HTMLButtonElement).disabled).toBe(true);
    expect((panel.getByRole('textbox', { name: 'Page where guests book' }) as HTMLInputElement).disabled).toBe(true);
    expect((panel.getByRole('textbox', { name: 'Rules, in plain English' }) as HTMLTextAreaElement).disabled).toBe(true);
    expect(panel.queryByRole('switch', { name: 'Takes bookings' })).toBeNull();
    expect(panel.queryByRole('button', { name: /^Take .* off$/ })).toBeNull();
    expect(panel.queryByRole('textbox', { name: 'New question' })).toBeNull();
    fireEvent.click(panel.getByRole('combobox', { name: 'Time between meetings' }));
    const none = await screen.findByRole('option', { name: 'None' });
    fireEvent.pointerDown(none, { pointerType: 'mouse' });
    fireEvent.click(none);
    await waitFor(() => expect(changes().map((c) => c.body)).toEqual([{ policy: { buffer: 0 } }]));
  });

  it('reminds bookers by email or text, keeping the times it does not show', async () => {
    const reminders = { email_minutes_before: [60, 15], sms_minutes_before: [] };
    endpoints = [endpoint({ can_edit: false, policy: { ...endpoint().policy, reminders } })];
    const panel = await open();
    const box = (name: string) => panel.getByRole('checkbox', { name });
    expect(box('Email 1 hour before').getAttribute('aria-checked')).toBe('true');
    fireEvent.click(box('Email 1 hour before'));
    await waitFor(() => expect(changes()).toHaveLength(1));
    expect(changes()[0]?.body).toEqual({ policy: { reminders: { email_minutes_before: [15], sms_minutes_before: [] } } });
    fireEvent.click(box('SMS 24 hours before'));
    await waitFor(() => expect(changes()).toHaveLength(2));
    expect(changes()[1]?.body).toEqual({ policy: { reminders: { email_minutes_before: [60, 15], sms_minutes_before: [1440] } } });
  });

  it('names a new question’s answer once, from its words', () => {
    expect(questionId('How many units?', [])).toBe('how_many_units');
    expect(questionId('How many units?', ['how_many_units'])).toBe('how_many_units_2');
    expect(questionId('100% sure?', [])).toBe('sure');
    expect(questionId('¿?', [])).toBe('question');
  });
});

describe('working hours', () => {
  const open = async () => {
    show(WEEK);
    const head = (await screen.findByRole('heading', { name: 'Calendar' })).closest('header') as HTMLElement;
    fireEvent.click(within(head).getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Working hours & shifts' }));
    return within(await screen.findByRole('dialog', { name: 'Working hours & shifts' }));
  };
  const days = async (dialog: Awaited<ReturnType<typeof open>>, name: string) => {
    const row = within(await dialog.findByRole('region', { name }));
    fireEvent.click(row.getByRole('button', { name: new RegExp(`^${name}`) }));
    return row.getByRole('button', { name: 'Sat' }) as HTMLButtonElement;
  };

  it('are yours to change, and a teammate’s only to see', async () => {
    const dialog = await open();
    expect((await days(dialog, 'Ana Rivera')).disabled).toBe(true);
    fireEvent.click(await days(dialog, 'Max Lee'));
    await waitFor(() => expect(sent.filter((s) => s.method === 'PUT')).toEqual([{ method: 'PUT', url: '/api/v2/calendar/settings/human:me', body: { work_days: 'mon,tue,wed,thu,fri,sat' } }]));
  });

  it('of a teammate are an admin’s to change', async () => {
    cals = [person('human:me', 'Max Lee', true), { ...person('human:ana', 'Ana Rivera', false), can_set_hours: true }];
    const dialog = await open();
    fireEvent.click(await days(dialog, 'Ana Rivera'));
    await waitFor(() => expect(sent.filter((s) => s.method === 'PUT')).toEqual([{ method: 'PUT', url: '/api/v2/calendar/settings/human:ana', body: { work_days: 'mon,tue,wed,thu,fri,sat' } }]));
  });

  it('pressed again before the first is saved keep both presses, sent in order', async () => {
    const answers: (() => void)[] = [];
    const server = fetch;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      if (init?.method === 'PUT') await new Promise<void>((done) => answers.push(done));
      return server(url, init);
    });
    const puts = () => sent.filter((s) => s.method === 'PUT').map((s) => s.body);
    const dialog = await open();
    const sat = await days(dialog, 'Max Lee');
    fireEvent.click(sat);
    await waitFor(() => expect(sat.getAttribute('aria-pressed')).toBe('true'));
    fireEvent.click(within(dialog.getByRole('region', { name: 'Max Lee' })).getByRole('button', { name: 'Mon' }));
    await waitFor(() => expect(answers).toHaveLength(1));
    expect(puts()).toEqual([]);
    answers[0]?.();
    await waitFor(() => expect(answers).toHaveLength(2));
    answers[1]?.();
    await waitFor(() => expect(puts()).toEqual([{ work_days: 'mon,tue,wed,thu,fri,sat' }, { work_days: 'tue,wed,thu,fri,sat' }]));
  });
});
