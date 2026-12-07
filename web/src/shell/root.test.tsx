import { QueryClientProvider } from '@tanstack/react-query';
import { createBrowserHistory, createMemoryHistory, createRootRoute, createRoute, createRouter, Link, Outlet, redirect, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi, type MockInstance } from 'vitest';
import { ApiError } from '@/api/client';
import { queryClient } from '@/data/query-client';
import { forgetRecentViews, readRecentViews } from '@/data/recentViews';
import { Route as root } from '@/routes/__root';
import { Route as landingRoute } from '@/routes/index';
import { resetDesktopReports, type TicoDesktop } from '@/desktop';
import { run } from '@/actions/run';
import { reportError } from '@/features/support/routing';
import type * as TasksRouting from '@/features/tasks/routing';
import { forgetPlaces, holdRow } from '@/lib';
import { openSearch } from '@/search';
import { router as appRouter } from '@/router';
import { showPageName } from '@/tico/pageName';
import { PageFault } from './PageFault';
import { tabTitle, useTabTitle } from './title';

/* The root as the app draws it, with the features around the shell stood in: the second chat for Tico support, the
   desktop app's small call window, and what the page tells the desktop app. */

const { gate, q, catchUpRead, lists, pages, ranked, rankFails, listFails, owners, asks, hops, needsRead, shellDraws } = vi.hoisted(() => ({
  /** Needs you read as the app reads it (GET /needs-you), where a test serves it: else the stand-in below. */
  needsRead: { real: false },
  /** Where `/task/<n>` passes on to, as its route does once the task is read: none unless a test names one. */
  hops: {} as Record<string, string>,
  /** The asks agents put to Maya that wait (`asks`, from Needs you's items). */
  asks: [] as { id: string; kind?: 'ask'; by: string; pipeline: string | null; href: string | null; task?: string; wait?: string }[],
  gate: { screen: null as string | null, setup: false },
  /** Each page's owner, as GET /page-owners answers: none unless a test names one. */
  owners: {} as Record<string, { bot: string | null; own?: boolean }>,
  /** Each pipeline's open tasks, as its list read gives them. */
  lists: {} as Record<string, unknown[]>,
  /** More of a pipeline's first read where a test names it: `next_after`, the counts. */
  pages: {} as Record<string, Record<string, unknown>>,
  /** A stage's open tasks in Tico's order (its read by priority), where a test names it: else its list read's rows. */
  ranked: {} as Record<string, unknown[]>,
  /** How many of the next reads by priority fail (a 503, not tried again). */
  rankFails: { n: 0 },
  /** How many of the next pipeline list reads fail (a 503, not tried again). */
  listFails: { n: 0 },
  q: <T,>(key: string, data: T) => ({ queryKey: [key], queryFn: async () => data, staleTime: Infinity }),
  catchUpRead: vi.fn(async () => ({ count: 0, items: [] })),
  /** How many times the shell drew itself (it asks whether a file is open, once a draw). */
  shellDraws: { n: 0 },
}));
/** The company's config read, held back where a test holds it (a slow reload). */
const config = vi.hoisted(() => ({ held: null as Promise<void> | null }));
/** How many more times the Risk page breaks as it draws (a 500 from its read). */
const risk = vi.hoisted(() => ({ fails: 0 }));

// the router module only: the app's pages are not needed to know what it draws for a page that breaks
vi.mock('@/routeTree.gen', () => ({ routeTree: createRootRoute() }));
vi.mock('@/live/follow', () => ({ useFollow: vi.fn(), follow: vi.fn(() => () => {}) }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
const power = vi.hoisted(() => ({ now: undefined as { available: boolean } | undefined }));
vi.mock('@/tico/power', () => ({ useTicoPower: () => power.now }));
vi.mock('@/tico', async (orig) => ({
  ...(await orig<object>()),
   TicoSheet: () => <aside aria-label="Tico">Tico</aside>,
   // the rail's threads and who the open thread pings (tico/TicoDock.tsx)
   TicoDock: () => <nav aria-label="Threads">threads</nav>,
   useThreadPings: () => new Map(),
   // tico/Intro.test.tsx tests the intros
   PageIntro: () => null }));
vi.mock('@/conversation', async (orig) => ({
  ...(await orig<object>()),
   ticoRoomQuery: { queryKey: ['tico-room'], queryFn: async () => 'room', staleTime: Infinity } }));
const liveNow = vi.hoisted(() => ({ status: 'live' as 'live' | 'offline' }));
vi.mock('@/live', async (orig) => ({
  ...(await orig<object>()),
   startLive: vi.fn(), useLiveStatus: () => liveNow.status }));
vi.mock('@/data', async (orig) => ({
  ...(await orig<object>()),
  meQuery: {
    queryKey: ['me'],
    queryFn: async () => {
      if (gate.screen) throw new Error('signed out');
      return { id: 'human:maya', email: 'maya@example.com' };
    },
    staleTime: Infinity,
    retry: false,
  },
  configQuery: {
    queryKey: ['config'],
    queryFn: async () => {
      if (config.held) await config.held;
      return { company_name: 'Fernhill', app_name: 'Tico', visual_origin: 'https://files.example.com' };
    },
    staleTime: Infinity,
  },
  directoryQuery: { queryKey: ['directory'], queryFn: async () => ({ actors: [], byId: {} }), staleTime: Infinity },
  recordVisit: vi.fn(),
  useHeldCount: () => 0,
  pageOwnersQuery: { queryKey: ['settings', 'page-owners'], queryFn: async () => ({ pages: owners, canChange: false }), staleTime: Infinity },
}));
// A feature's routing.ts is what the first load carries (the gate, counts, reads); its exports.ts the parts the root
// loads when they first have something to show.
vi.mock('@/features/start/exports', () => ({ SetupChat: () => null }));
vi.mock('@/features/start/routing', () => ({
  StartScreen: ({ screen }: { screen: string }) => <p>start: {screen}</p>,
  useStartGate: () => ({ screen: gate.screen, error: null, retry: () => {}, busy: false }),
  useSetupOwed: () => gate.setup,
  useSetupTranscript: () => [],
  landing: async () => (gate.screen ? null : { setup: gate.setup }),
}));
const call = vi.hoisted(() => ({ phase: 'idle' }));
vi.mock('@/features/calls/pages', () => ({
  CallBar: () => <div>call bar</div>,
  CallSide: ({ ticoBeside }: { ticoBeside?: boolean }) => <p>{ticoBeside ? 'Tico beside the call' : 'the call alone'}</p>,
  RingCard: () => null,
  StartCall: ({ open }: { open: boolean }) => (open ? <p>start call</p> : null),
}));
vi.mock('@/features/calls/routing', () => ({
  ringingQuery: q('ringing', { calls: [] }),
  callQuery: (id: string) => q(`call:${id}`, { id, title: 'Pricing review' }),
  TOGGLE_MUTE: 'calls.toggleMute',
  useCall: () => ({ muted: false, phase: call.phase }),
  isCallActive: (c: { phase: string }) => c.phase === 'live',
}));
vi.mock('@/features/improve/routing', () => ({ improvePendingQuery: q('improve', 0) }));
vi.mock('@/features/library/routing', () => ({ useFileOpen: () => (shellDraws.n++, false), takeHelperCode: (at: string) => at }));
vi.mock('@/features/tasks/routing', async () => {
  const real = await vi.importActual<typeof TasksRouting>('@/features/tasks/routing');
  return {
  useFlowCountRefresh: real.useFlowCountRefresh,
  flowCountQuery: real.flowCountQuery,
  useFlowListLive: real.useFlowListLive,
  // the Dot beside an open task: what Needs you names
  useNeedsYou: real.useNeedsYou,
  waitsOnMe: real.waitsOnMe,
  needsYouIds: real.needsYouIds,
  needsYouLeft: real.needsYouLeft,
  needsYouWithout: real.needsYouWithout,
  isNeedsYouRead: real.isNeedsYouRead,
  leaveNeedsYou: real.leaveNeedsYou,
  settleNeedsYou: real.settleNeedsYou,
  needsYouRows: real.needsYouRows,
  useNeedsYouDrawn: real.useNeedsYouDrawn,
  useNeedsYouRead: real.useNeedsYouRead,
  // the real address checks: the list beside a task reads its pipeline with the filters its board had
  filtersOf: real.filtersOf,
  validateTasksSearch: real.validateTasksSearch,
  inOrder: real.inOrder,
  isFiltered: real.isFiltered,
  sortOf: real.sortOf,
  stageCount: real.stageCount,
  loadListTools: real.loadListTools,
  loadMore: vi.fn(async () => {}),
  // the real key (a stage by priority), its rows served here
  stagePriorityQuery: vi.fn((pipeline: string, stage: string, f: TasksRouting.Filters) => ({
    ...real.stagePriorityQuery(pipeline, stage, f),
    queryFn: async () => {
      if (rankFails.n > 0) {
        rankFails.n -= 1;
        throw new ApiError(503, 'starting', 'Starting');
      }
      return { tasks: ranked[stage] ?? (lists[pipeline] ?? []).filter((r) => (r as { stage_id: string }).stage_id === stage), cursor: '' };
    },
    staleTime: Infinity,
  })),
  useStageSort: vi.fn(() => false),
  pipelineTasksQuery: vi.fn((pipeline: string, f: object) => ({
    queryKey: ['tasks', 'list', pipeline, JSON.stringify(f)],
    queryFn: async () => {
      if (listFails.n > 0) {
        listFails.n -= 1;
        throw new ApiError(503, 'starting', 'Starting');
      }
      return { tasks: lists[pipeline] ?? [], cursor: '', ...pages[pipeline] };
    },
    staleTime: Infinity,
  })),
  flowQuery: {
    queryKey: ['flow'],
    queryFn: async (ctx: never) => (needsRead.real ? real.flowQuery.queryFn!(ctx) : { count: 4, items: [], asks: [...asks] }),
    staleTime: Infinity,
  },
  pipelinesQuery: q('pipelines', []),
  roadmapPipeline: () => null,
  firstPipeline: (p: { id: string }[]) => p[0]?.id ?? null,
  };
});
vi.mock('@/features/team/exports', () => ({
  TeammateChat: () => null,
  AddTeammate: ({ team }: { team: string }) => <p>add teammate onto {team}</p>,
  TeamAccess: () => null,
}));
// the task modal a stand-in, drawn while the address names a task (features/task tests it); `broken`, it fails to draw
const taskModal = vi.hoisted(() => ({ broken: false }));
vi.mock('@/features/task/exports', async () => {
  const { useLocation } = await import('@tanstack/react-router');
  return {
    TaskModal: () => {
      if (taskModal.broken) throw new Error('the task did not load');
      return useLocation({ select: (l) => 'task' in (l.search as object) }) ? <p>task modal</p> : null;
    },
  };
});
vi.mock('@/features/team/routing', () => ({
  whoHref: (a: { id: string }) => `/team/${a.id.slice(a.id.indexOf(':') + 1)}`,
  groupsQuery: q('groups', []),
  teammateAccessQuery: () => q('team-access', null),
  validateTeamSearch: (s: { add?: unknown }) => (s.add === 'pick' ? { add: 'pick' } : {}),
}));
vi.mock('@/features/threads/exports', () => ({
  ChatSheet: () => <p>a teammate chat</p>,
  MessagePick: () => null,
  TeamThread: () => <p>the team thread</p>,
  threadQuery: (id: string) => q(`thread:${id}`, null),
}));
// the DMs the rail Team's Recent order reads (GET /api/v2/threads)
const dmRows = vi.hoisted(() => ({ rows: [] as object[] }));
vi.mock('@/features/threads/routing', async () => ({
  ...(await vi.importActual<object>('@/features/threads/routing').then((m) => {
    const { asksOf, isDm, othersOf } = m as Record<string, unknown>;
    return { asksOf, isDm, othersOf };
  })),
  threadQuery: (id: string) => q(`thread:${id}`, null),
  catchUpQuery: { ...q('catch-up', { count: 0, ids: [], mentions: [] }), queryFn: catchUpRead },
  threadListQuery: { queryKey: ['threads-list'], queryFn: async () => ({ rows: dmRows.rows, next: null }), initialPageParam: null, getNextPageParam: () => undefined, staleTime: Infinity },
}));
vi.mock('@/features/inbox/routing', () => ({
  inboxCountQuery: q('inbox-count', { main: 0, hidden: 0, snoozed: 0, capped: false, lanes: { tasks: 0, threads: 0, mail: 0 }, mail_status: 'unconfigured' }),
  countText: (n: number) => String(n),
}));
vi.mock('@/features/support/exports', () => ({ SupportChat: () => <p>support chat</p> }));
vi.mock('@/features/support/routing', () => ({ SUPPORT_CHAT: 'support', supportUnreadQuery: q('support-unread', 2), reportError: vi.fn() }));
vi.mock('@/pagekinds', async (orig) => ({
  ...(await orig<object>()),
   PanelHost: () => null, usePagePanelOpen: () => false }));
vi.mock('@/search', async (orig) => ({ ...(await orig<object>()), openSearch: vi.fn() }));
// Every press goes through the action layer as in the app; signing out stops there (it would leave the page).
vi.mock('@/actions/run', async (orig) => {
  const actual = await orig<{ run: typeof run }>();
  return { ...actual, run: vi.fn((id: string, input: unknown, opts: { via: 'click' }) => (id === 'settings.signOut' ? Promise.resolve({ ok: true }) : actual.run(id, input, opts))) };
});

const MAYA = { id: 'human:maya', kind: 'person', name: 'Maya Okafor' };
const QA = { id: 'bot:qa', kind: 'agent', name: 'QA Owner', slug: 'qa', team: 'Engineering' };
// the directory knows each teammate by their full id and their bare one, as buildDirectory does
const people = (...actors: { id: string }[]) =>
  queryClient.setQueryData(['directory'], { actors, byId: Object.fromEntries(actors.flatMap((a) => [[a.id, a], [a.id.slice(a.id.indexOf(':') + 1), a]])) });

function show(at: string, browser = false, opened?: (p: { pipeline: string; task: string; tab?: string }) => ReactNode) {
  const page = createRoute({ getParentRoute: () => root, path: '/', component: () => <main className="pane page"><h1>Home</h1></main> });
  const call = createRoute({ getParentRoute: () => root, path: '/call/$room', component: () => <main className="pane cw">call page</main> });
  const calendar = createRoute({ getParentRoute: () => root, path: '/calendar', component: () => <main className="pane page"><h1>Calendar page</h1></main> });
  const task = createRoute({
    getParentRoute: () => root,
    path: '/task/$task',
    beforeLoad: ({ params }) => {
      if (hops[params.task]) throw redirect({ href: hops[params.task], replace: true });
    },
    component: () => <main className="pane page"><h1>A task</h1></main>,
  });
  const tasks = createRoute({ getParentRoute: () => root, path: '/tasks/', component: () => <main className="pane page"><h1>Tasks</h1></main> });
  const needs = createRoute({ getParentRoute: () => root, path: '/needs-you', component: () => <main className="pane page"><h1>Needs you page</h1></main> });
  const editor = createRoute({ getParentRoute: () => root, path: '/tasks/$pipeline/edit', component: () => <main className="pane page"><h1>Edit pipeline</h1></main> });
  // a board whose card opens task 7 as the board's own card does: under its pipeline
  const board = createRoute({
    getParentRoute: () => root,
    path: '/tasks/$pipeline',
    component: () => (
      <main className="pane page">
        <h1>Board</h1>
        <Link to="/tasks/$pipeline/$task" params={{ pipeline: 'eng', task: '7' }} data-list="eng">
          Bulk edit stock
        </Link>
      </main>
    ),
  });
  // an open task: a stand-in, or the page a test hands in (`opened`)
  const open = createRoute({
    getParentRoute: () => root,
    path: '/tasks/$pipeline/$task',
    component: function OpenTask() {
      const p = open.useParams();
      return opened ? opened(p) : <main className="pane page"><h1>An open task</h1></main>;
    },
  });
  const tab = createRoute({
    getParentRoute: () => root,
    path: '/tasks/$pipeline/$task/$tab',
    component: function OpenTab() {
      const p = tab.useParams();
      return opened ? opened(p) : <main className="pane page"><h1>An open task</h1></main>;
    },
  });
  const finance = createRoute({ getParentRoute: () => root, path: '/company/finance', component: () => <main className="pane page"><h1>Finance</h1></main> });
  // the root draws Team's page itself (AppTeam); the route only gives the address a page
  const team = createRoute({ getParentRoute: () => root, path: '/team/', component: () => null });
  const mate = createRoute({ getParentRoute: () => root, path: '/team/$who', component: () => <main className="pane page"><h1>Their page</h1></main> });
  // a page whose read fails while `risk.fails` lasts, shown by the app's own fault page
  const riskPage = createRoute({
    getParentRoute: () => root,
    path: '/company/risk',
    errorComponent: PageFault,
    component: function Risk() {
      if (risk.fails > 0) {
        risk.fails--;
        throw new ApiError(500, 'server_error', 'The server broke');
      }
      return <main className="pane page"><h1>Risk</h1></main>;
    },
  });
  const router = createRouter({ routeTree: root.addChildren([page, call, calendar, task, tasks, needs, editor, board, open, tab, finance, team, mate, riskPage]),
    context: { queryClient },
    // the window's own history where a test needs what the phone's cards push onto it (shell/phone PhoneCards)
    history: browser ? (window.history.replaceState(null, '', at), createBrowserHistory()) : createMemoryHistory({ initialEntries: [at] }),
  });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

function fakeDesktop() {
  const t = {
    version: '1.0.0',
    platform: 'mac',
    companies: {
      list: vi.fn(async () => [
        { id: 'c1', origin: 'http://x', name: 'Fernhill', email: 'maya@example.com', active: true, self: true, signedOut: false, needs: 0 },
        { id: 'c2', origin: 'http://y', name: 'Okafor Garden Tours', email: 'maya@example.com', active: false, self: false, signedOut: false, needs: 3 },
      ]),
      switchTo: vi.fn(),
      add: vi.fn(),
      remove: vi.fn(),
      reportSelf: vi.fn(),
      onChange: vi.fn(() => () => {}),
    },
    setBadge: vi.fn(),
    callWindow: { open: vi.fn(async () => {}), close: vi.fn(), setOnTop: vi.fn(), onState: vi.fn(() => () => {}) },
    app: { updateState: vi.fn(), restartToUpdate: vi.fn(), checkForUpdates: vi.fn(), showLog: vi.fn(), logTail: vi.fn(), openAtLogin: vi.fn() },
    setFilesOrigin: vi.fn(),
    reportCall: vi.fn(),
  } satisfies TicoDesktop;
  (window as { tico?: TicoDesktop }).tico = t;
  return t;
}

beforeEach(() => {
  gate.screen = null;
  gate.setup = false;
  catchUpRead.mockClear();
  queryClient.clear();
  queryClient.setQueryData(['flow', 'count'], { count: 4, wakeAt: null });
  forgetPlaces();
  for (const k of Object.keys(lists)) delete lists[k];
  for (const k of Object.keys(pages)) delete pages[k];
  for (const k of Object.keys(ranked)) delete ranked[k];
  rankFails.n = 0;
  listFails.n = 0;
  for (const k of Object.keys(owners)) delete owners[k];
  for (const k of Object.keys(hops)) delete hops[k];
  needsRead.real = false;
  asks.length = 0;
  config.held = null;
  risk.fails = 0;
  liveNow.status = 'live';
  resetDesktopReports();
});
afterEach(() => {
  delete (window as { tico?: TicoDesktop }).tico;
});

describe('the root', () => {
  it('draws the rail while the first page loads, and the desk reads no catch-up (its Team has no ask dots)', async () => {
    let open!: () => void;
    const loading = new Promise<void>((resolve) => { open = resolve; });
    const page = createRoute({
      getParentRoute: () => root,
      path: '/slow',
      loader: () => loading,
      pendingComponent: () => <p>Opening page</p>,
      component: () => <p>Page opened</p>,
    });
    const router = createRouter({
      routeTree: root.addChildren([page]),
      context: { queryClient },
      history: createMemoryHistory({ initialEntries: ['/slow'] }),
      defaultPendingMs: 0,
      defaultPendingMinMs: 0,
    });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    expect(await screen.findByText('Opening page')).toBeTruthy();
    expect(screen.getByRole('navigation', { name: 'Main' })).toBeTruthy();
    expect(catchUpRead).not.toHaveBeenCalled();
    await act(async () => open());
    expect(await screen.findByText('Page opened')).toBeTruthy();
    expect(catchUpRead).not.toHaveBeenCalled();
  });

  it('draws Tico support across the stage for ?chat=support, the Assistant hidden, and the rail’s Help shows its unread count', async () => {
    show('/?chat=support');
    const sheet = await screen.findByRole('complementary', { name: 'Tico support' });
    expect(await within(sheet).findByText('support chat')).toBeTruthy();
    expect(sheet.closest('.desk-ws')).toBeTruthy();
    expect(document.querySelector('.desk-tico')?.hasAttribute('hidden')).toBe(true);
    expect(document.querySelector('.shell-frame')?.getAttribute('data-arrangement')).toBe('chat');
    expect(await screen.findByRole('button', { name: 'Tico support, 2 unread' })).toBeTruthy();
  });

  it("draws the desktop's small call window as the call page alone: no Tico, menu or call bar", async () => {
    show('/call/abc?window=1');
    expect(await screen.findByText('call page')).toBeTruthy();
    expect(document.querySelector('.shell-callwin>.cw')).toBeTruthy();
    expect(document.querySelector('.shell-frame')).toBeNull();
    expect(screen.queryByRole('navigation', { name: 'Main' })).toBeNull();
    expect(screen.queryByRole('complementary', { name: 'Tico' })).toBeNull();
    expect(screen.queryByText('call bar')).toBeNull();
  });

  it('sends a teammate’s chat address (?chat=bot:…) to their view, /team/<who> @s1192', async () => {
    people(MAYA, QA);
    const router = show('/?chat=bot:qa');
    await waitFor(() => expect(router.state.location.pathname).toBe('/team/qa'));
    expect(router.state.location.search).toEqual({});
  });

  it('builds the Team column from who reports to whom, every row drawn, brings the team ?team= names (an old team link) into view, and Add teammate onto it from ?add=', async () => {
    localStorage.clear();
    const em = { id: 'bot:em', kind: 'agent', name: 'Engineering Manager', slug: 'em', teamId: 'eng', reportsTo: 'human:maya' };
    const qa = { ...QA, teamId: 'eng', reportsTo: 'bot:em' };
    const tool = { id: 'bot:tico', kind: 'agent', name: 'Assistant', slug: 'assistant', assistant: true, reportsTo: 'human:maya' };
    const actors = [MAYA, em, qa, tool];
    queryClient.setQueryData(['directory'], {
      actors,
      byId: Object.fromEntries(actors.map((a) => [a.id, a])),
      teams: [{ id: 'eng', name: 'Engineering', parent: '', order: 0, lead: '' }],
    });
    const scrolled: Element[] = [];
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled.push(this);
    };
    try {
      show('/team?team=eng&add=pick');
      expect(await screen.findByText('add teammate onto eng')).toBeTruthy();
      const team = within(await screen.findByRole('complementary', { name: 'Team' }));
      // the head: a new chat and a call
      expect(team.getByRole('button', { name: 'Message' })).toBeTruthy();
      expect(team.getByRole('button', { name: 'Call' })).toBeTruthy();
      // the team the address names: its first row (your direct report, who heads it) marked and brought into view
      const lead = await team.findByRole('link', { name: 'Engineering Manager' });
      expect(lead.classList.contains('is-hl')).toBe(true);
      await waitFor(() => expect(scrolled).toContain(lead.closest('[data-row]')));
      // its More, reached by the keys: Add teammate, Rules
      fireEvent.click(team.getByRole('button', { name: 'More for Engineering' }));
      expect(await screen.findByRole('menuitem', { name: 'Add teammate' })).toBeTruthy();
      fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
      // each row opens their view, with no light, mark or dot; you and the Assistant are no rows
      expect((await team.findByRole('link', { name: 'QA Owner' })).getAttribute('href')).toBe('/team/qa');
      expect(lead.getAttribute('href')).toBe('/team/em');
      expect(team.queryByRole('link', { name: 'Assistant' })).toBeNull();
      expect(document.querySelector('.desk-org [data-light], .desk-org .desk-mark')).toBeNull();
    } finally {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
      localStorage.clear();
    }
  });

  it('opens each mode across the stage, the Assistant hidden behind it: Tasks lit on a board, Team’s page on its org chart', async () => {
    const router = show('/tasks/eng');
    const board = await screen.findByRole('heading', { name: 'Board' });
    expect(board.closest('.desk-ws')).toBeTruthy();
    expect(document.querySelector('.desk-tico')?.hasAttribute('hidden')).toBe(true);
    // no Maximize: every page has the whole stage
    expect(screen.queryByRole('button', { name: 'Maximize' })).toBeNull();
    // the rail: the Assistant's threads (tico's own part), then Tasks and Company, then the Team section
    const rail = within(screen.getByRole('navigation', { name: 'Main' }));
    expect(rail.getByRole('navigation', { name: 'Threads' })).toBeTruthy();
    const modes = within(document.querySelector<HTMLElement>('.desk-modes')!);
    expect(modes.getAllByRole('link').map((l) => l.textContent)).toEqual(['Tasks', 'Company']);
    expect(modes.getByRole('link', { name: 'Tasks' }).getAttribute('aria-current')).toBe('page');
    expect(rail.getByRole('region', { name: 'Team' })).toBeTruthy();
    // Team's own page, visited directly, still draws the chart across the stage
    await act(() => router.navigate({ href: '/team' }));
    expect((await screen.findByRole('complementary', { name: 'Team' })).closest('.desk-ws')).toBeTruthy();
    expect(modes.getByRole('link', { name: 'Tasks' }).hasAttribute('aria-current')).toBe(false);
  });

  it('the rail’s Team: the org chart, or Recent with the teammates you were last with on top; a row opens them over the page, and it folds', async () => {
    const em = { id: 'bot:em', kind: 'agent', name: 'Engineering Manager', slug: 'em', reportsTo: 'human:maya' };
    const qa = { ...QA, reportsTo: 'bot:em' };
    people(MAYA, em, qa);
    // a DM with QA Owner, a while ago
    dmRows.rows = [{ id: 'dm1', audience: 'personal', dm_with: [{ actor: 'human:maya' }, { actor: 'bot:qa' }], last_message_at: '2026-01-01T00:00:00Z' }];
    try {
      const router = show('/tasks/eng');
      await screen.findByRole('heading', { name: 'Board' });
      const team = within(screen.getByRole('region', { name: 'Team' }));
      const names = () => team.queryAllByRole('link').map((l) => l.getAttribute('title'));
      // the chart's order, QA under the manager they report to
      await waitFor(() => expect(names()).toEqual(['Engineering Manager', 'QA Owner']));
      expect(team.getByRole('button', { name: 'Org' }).getAttribute('aria-pressed')).toBe('true');
      expect(team.getByRole('button', { name: 'Message' })).toBeTruthy();
      expect(team.getByRole('button', { name: 'Call' })).toBeTruthy();
      // Recent: QA Owner, written with, on top
      fireEvent.click(team.getByRole('button', { name: 'Recent' }));
      await waitFor(() => expect(names()).toEqual(['QA Owner', 'Engineering Manager']));
      // a row opens their view as a modal, the rail held behind it, and Esc comes back to the board
      fireEvent.click(team.getByRole('link', { name: 'Engineering Manager' }));
      expect(await screen.findByRole('dialog', { name: 'Teammate' })).toBeTruthy();
      expect(router.state.location.pathname).toBe('/team/em');
      expect(screen.getByRole('navigation', { name: 'Main', hidden: true }).hasAttribute('inert')).toBe(true);
      fireEvent.keyDown(document, { key: 'Escape' });
      await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/eng'));
      expect(await screen.findByRole('heading', { name: 'Board' })).toBeTruthy();
      // opened just now, the manager is the latest
      await waitFor(() => expect(names()).toEqual(['Engineering Manager', 'QA Owner']));
      // folded, the list goes, and stays folded
      fireEvent.click(team.getByRole('button', { name: 'Team' }));
      expect(team.queryAllByRole('link')).toHaveLength(0);
      expect(team.getByRole('button', { name: 'Team' }).getAttribute('aria-expanded')).toBe('false');
      expect(localStorage.getItem('tico-next:desk.team.open.v1')).toBe('false');
    } finally {
      dmRows.rows = [];
      localStorage.clear();
    }
  });

  it('lights Company on a page under it, with Company’s strip of pages over the page', async () => {
    show('/company/finance');
    const page = await screen.findByRole('heading', { name: 'Finance' });
    const rail = within(screen.getByRole('navigation', { name: 'Main' }));
    expect(rail.getByRole('link', { name: 'Company' }).getAttribute('aria-current')).toBe('page');
    const strip = within(screen.getByRole('navigation', { name: 'Company pages' }));
    expect(strip.getByRole('link', { name: 'Finance' }).getAttribute('aria-current')).toBe('page');
    expect(strip.getByRole('link', { name: 'Overview' }).getAttribute('href')).toBe('/company');
    expect(strip.getByRole('link', { name: 'Rules' }).getAttribute('href')).toBe('/rules');
    expect(strip.getByRole('link', { name: 'Automations' }).getAttribute('href')).toBe('/company/routines');
    expect(screen.getByRole('navigation', { name: 'Company pages' }).closest('.desk-wspage')).toBe(page.closest('.desk-wspage'));
  });

  it('a page opened from a chat (via=thread) takes the Workspace, the chat a step back', async () => {
    show('/tasks/eng?chat=support&via=thread');
    expect((await screen.findByRole('heading', { name: 'Board' })).closest('.desk-ws')).toBeTruthy();
    expect(document.querySelector('.desk-ws')?.textContent).not.toContain('support chat');
  });

  it('a teammate’s view is a modal over the stage; Esc goes back to the page before it, past the view’s own tabs', async () => {
    people(MAYA, QA);
    const router = show('/tasks/eng');
    await screen.findByRole('heading', { name: 'Board' });
    await act(() => router.navigate({ href: '/team/qa' }));
    const modal = await screen.findByRole('dialog', { name: 'Teammate' });
    expect(modal.getAttribute('aria-modal')).toBe('true');
    expect(within(modal).getByRole('heading', { name: 'Their page' })).toBeTruthy();
    // the rail stays drawn behind it, out of the keys' reach
    expect(document.querySelector('.desk-rail')?.hasAttribute('inert')).toBe(true);
    await act(() => router.navigate({ href: '/team/qa?tab=settings' }));
    fireEvent.keyDown(document, { key: 'Escape' });
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/eng'));
    expect(screen.queryByRole('dialog', { name: 'Teammate' })).toBeNull();
  });

  it('a teammate opened from Team shows over the org chart, and a press on the scrim goes back to it', async () => {
    people(MAYA, QA);
    const router = show('/team');
    await screen.findByRole('complementary', { name: 'Team' });
    await act(() => router.navigate({ href: '/team/qa' }));
    await screen.findByRole('dialog', { name: 'Teammate' });
    expect(document.querySelector('.desk-ws[inert] .desk-team')).toBeTruthy();
    expect(document.querySelector('.desk-tico')?.hasAttribute('hidden')).toBe(true);
    fireEvent.click(document.querySelector('.desk-scrim')!);
    await waitFor(() => expect(router.state.location.pathname).toBe('/team'));
  });

  it('Cmd+J goes to the Assistant from any page', async () => {
    const router = show('/tasks/eng');
    await screen.findByRole('heading', { name: 'Board' });
    fireEvent.keyDown(document, { key: 'j', metaKey: true });
    await waitFor(() => expect(router.state.location.pathname).toBe('/'));
    expect(document.querySelector('.desk-tico')?.hasAttribute('hidden')).toBe(false);
  });

  /* J1c (Dec 2): on a desktop the company and you are in the title bar, right of the trail; the menu's head keeps the
     "?" and its fold. Your face opens your rows; the wheel beside the company's name opens its settings. */
  it('the title bar holds the company and you: your face opens you with the theme and Sign out; the wheel, the company’s settings @s1189 @s1206', async () => {
    people(MAYA, QA);
    const router = show('/');
    const nav = await screen.findByRole('navigation', { name: 'Main' });
    // the desk's rail: no company pick, no Settings; Help at its foot
    expect(within(nav).queryByRole('button', { name: /^Fernhill/ })).toBeNull();
    expect(within(nav).queryByRole('link', { name: 'Settings' })).toBeNull();
    expect(within(nav).getByRole('button', { name: /^Tico support/ })).toBeTruthy();
    // the title bar: the company with its wheel over the rail, search, then the trail and you
    const title = document.querySelector<HTMLElement>('.shell-title')!;
    expect(within(title).getByRole('navigation', { name: 'Breadcrumb' }).closest('.shell-title-end')).toBeTruthy();
    expect(within(title).getByRole('group', { name: 'Companies' }).closest('.shell-title-start')).toBeTruthy();
    // the company's name comes with the config, which may land after the menu draws
    await waitFor(() => expect(within(title).getByRole('group', { name: 'Companies' }).textContent).toContain('Fernhill'));
    const pick = await within(title).findByRole('button', { name: 'Maya Okafor' });
    fireEvent.click(pick);
    const menu = await screen.findByRole('menu');
    const rows = [...menu.querySelectorAll('.menu-group-label, [role="menuitem"], [role="separator"], [role="group"][aria-label="Theme"]')].map((e) =>
      e.getAttribute('role') === 'separator' ? '—' : e.getAttribute('aria-label') === 'Theme' ? 'theme' : e.textContent,
    );
    expect(rows).toEqual(['MOMaya Okaformaya@example.com', 'theme', 'Sign out']);
    expect(within(menu).queryByText('My page')).toBeNull();
    // the theme: three icons, each named
    for (const [name, theme] of [['Light', 'light'], ['Auto', 'system'], ['Dark', 'dark']] as const) {
      fireEvent.click(within(menu).getByRole('button', { name }));
      expect(vi.mocked(run)).toHaveBeenCalledWith('settings.setTheme', { theme }, { via: 'click' });
      // the settings actions load with the first press: each pick lands before the next is pressed
      await act(() => vi.mocked(run).mock.results.at(-1)?.value as Promise<unknown>);
    }
    // your row: your own settings, in Settings' Account section
    fireEvent.click(within(menu).getByRole('menuitem', { name: /Maya Okafor/ }));
    expect(vi.mocked(run)).toHaveBeenCalledWith('shell.goTo', { to: '/settings/account' }, { via: 'click' });
    fireEvent.click(pick);
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    expect(vi.mocked(run)).toHaveBeenCalledWith('settings.signOut', {}, { via: 'click' });
    // the company's settings: the wheel right of its name
    fireEvent.click(within(title).getByRole('button', { name: 'Fernhill settings' }));
    expect(vi.mocked(run)).toHaveBeenCalledWith('shell.goTo', { to: '/settings' }, { via: 'click' });
    await waitFor(() => expect(router.state.location.pathname).toBe('/settings'));
  });

  it('the title bar’s search opens the one search, named for the company', async () => {
    show('/');
    await screen.findByRole('navigation', { name: 'Main' });
    const title = document.querySelector<HTMLElement>('.shell-title')!;
    fireEvent.click(await within(title).findByRole('button', { name: 'Search Fernhill' }));
    expect(vi.mocked(openSearch)).toHaveBeenCalled();
  });

  it('draws the call in the frame without ?window=1', async () => {
    show('/call/abc');
    expect(await screen.findByText('call page')).toBeTruthy();
    expect(document.querySelector('.shell-frame')?.getAttribute('data-arrangement')).toBe('call');
    // in the stage on the desk, the rail at its edge, and the trail leads back up: the company, the calendar, the call
    expect(document.querySelector('.desk-ws')?.textContent).toContain('call page');
    expect(screen.getByRole('navigation', { name: 'Main' })).toBeTruthy();
    const trail = screen.getByRole('navigation', { name: 'Breadcrumb' });
    await vi.waitFor(() => expect(trail.textContent).toContain('Pricing review'));
    expect(within(trail).getByRole('link', { name: 'Calendar' }).getAttribute('href')).toBe('/calendar');
    expect(within(trail).getAllByRole('link')[0]?.getAttribute('href')).toBe('/');
  });

  it('on the desk a call takes the stage, its side beside it', async () => {
    Object.defineProperty(window, 'innerWidth', { value: 1440, configurable: true });
    window.dispatchEvent(new Event('resize'));
    try {
      show('/call/abc');
      // the Assistant is not beside it, so the side keeps the call's own chat
      expect(await screen.findByText('the call alone')).toBeTruthy();
      expect(document.querySelector('.desk-side')?.textContent).toBe('the call alone');
      expect(document.querySelector('.desk-tico')?.hasAttribute('hidden')).toBe(true);
    } finally {
      Object.defineProperty(window, 'innerWidth', { value: 1024, configurable: true });
      window.dispatchEvent(new Event('resize'));
    }
  });

  it('on a phone, Company’s strip of pages heads each of them, as on a computer, and no other page', async () => {
    Object.defineProperty(window, 'innerWidth', { value: 390, configurable: true });
    window.dispatchEvent(new Event('resize'));
    try {
      const router = show('/company/finance');
      await screen.findByRole('heading', { name: 'Finance' });
      const strip = screen.getByRole('navigation', { name: 'Company pages' });
      expect(strip.closest('.phone > .pg')).toBeTruthy();
      expect(within(strip).getByRole('link', { name: 'Finance' }).getAttribute('aria-current')).toBe('page');
      await act(() => router.navigate({ href: '/tasks/eng' }));
      await screen.findByRole('heading', { name: 'Board' });
      expect(screen.queryByRole('navigation', { name: 'Company pages' })).toBeNull();
    } finally {
      Object.defineProperty(window, 'innerWidth', { value: 1024, configurable: true });
      window.dispatchEvent(new Event('resize'));
    }
  });

  it('on a phone, a call is the page: no card of its own, no trail over it, the bar under it', async () => {
    Object.defineProperty(window, 'innerWidth', { value: 390, configurable: true });
    window.dispatchEvent(new Event('resize'));
    try {
      show('/call/abc');
      const call = (await screen.findAllByText('call page')).find((el) => el.closest('.phone > .pg'));
      expect(call).toBeTruthy();
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(screen.queryByRole('navigation', { name: 'Breadcrumb' })).toBeNull();
      expect(document.querySelector('.phone')?.getAttribute('data-card')).toBe('none');
      expect(within(screen.getByRole('navigation', { name: 'Bar' })).getByRole('button', { name: 'Tico' })).toBeTruthy();
    } finally {
      Object.defineProperty(window, 'innerWidth', { value: 1024, configurable: true });
      window.dispatchEvent(new Event('resize'));
    }
  });
});

describe('the offline bar', () => {
  it('is one bar: at the rail’s foot on a wide window, right above the bar of icons on a phone', async () => {
    liveNow.status = 'offline';
    show('/');
    await screen.findByRole('navigation', { name: 'Main' });
    await waitFor(() => expect(document.querySelectorAll('.offbar')).toHaveLength(1));
    expect(document.querySelector('.offbar')?.closest('.desk-rail')).toBeTruthy();
    cleanup();
    Object.defineProperty(window, 'innerWidth', { value: 390, configurable: true });
    window.dispatchEvent(new Event('resize'));
    try {
      show('/');
      await waitFor(() => expect(document.querySelector('.phone > .ph-offline > .offbar')).toBeTruthy());
      expect(document.querySelectorAll('.offbar')).toHaveLength(1);
      expect(document.querySelector('.offbar')?.textContent).toBe('Offline · reconnecting');
    } finally {
      Object.defineProperty(window, 'innerWidth', { value: 1024, configurable: true });
      window.dispatchEvent(new Event('resize'));
    }
  });
});

describe('the Agent bar @4857', () => {
  const at = (w: number) =>
    act(() => {
      Object.defineProperty(window, 'innerWidth', { value: w, configurable: true });
      window.dispatchEvent(new Event('resize'));
    });
  beforeEach(() => localStorage.clear());
  afterEach(() => at(1024));

  /* The chat-first desk (shell/desk) has no Agent bar: a page's owner is a row of the Team column, whose chat opens in
     Tico's place from there. The bar stays a phone's (below). */
  it('is not drawn on a computer: the desk has no place for it', async () => {
    at(1440);
    people(MAYA, QA);
    owners.tasks = { bot: 'qa' };
    show('/tasks/eng');
    await screen.findByRole('navigation', { name: 'Main' });
    expect(document.querySelector('.desk')).toBeTruthy();
    expect(screen.queryByRole('complementary', { name: 'Chat with QA Owner' })).toBeNull();
  });

  it("on a phone is the Agent icon, with the page's fold: raising it and putting it down are kept @4857-S3", async () => {
    at(390);
    people(MAYA, QA);
    owners.tasks = { bot: 'bot:qa' };
    show('/tasks/eng');
    const icon = await screen.findByRole('button', { name: 'QA Owner' });
    expect(icon.getAttribute('aria-current')).toBeNull();
    fireEvent.click(icon);
    await waitFor(() => expect(JSON.parse(localStorage.getItem('tico-next:owner-bar.v1') ?? '{}')).toEqual({ 'human:maya': { tasks: false } }));
    expect(await screen.findByText('a teammate chat')).toBeTruthy();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    await waitFor(() => expect(JSON.parse(localStorage.getItem('tico-next:owner-bar.v1') ?? '{}')).toEqual({ 'human:maya': { tasks: true } }));
  });

  // an OK on a task in Engineering, its pipeline's agent being QA: Needs you's items as the server gives them
  const okOnTask = () => {
    asks.push({ id: 'n5', kind: 'ask', by: 'bot:qa', pipeline: 'eng', href: '/task/t1', task: 't1', wait: 'r1' });
    queryClient.setQueryData(['pipelines'], [{ id: 'eng', name: 'Engineering', stages: [], manager: 'bot:qa', owner: null }]);
  };
  const askRead = async () => {
    await waitFor(() => expect(queryClient.getQueryData<{ asks: unknown[] }>(['flow'])?.asks).toHaveLength(1));
    await act(async () => {});
  };

  it('on a phone keeps the board up when an OK from the owner waits on you: the ask stays behind the Agent icon', async () => {
    at(390);
    people(MAYA, QA);
    owners.tasks = { bot: 'bot:qa' };
    okOnTask();
    show('/tasks/eng');
    expect(await screen.findByRole('heading', { name: 'Board' })).toBeTruthy();
    const icon = await screen.findByRole('button', { name: 'QA Owner' });
    await askRead();
    expect(document.querySelector('.phone')?.getAttribute('data-card')).toBe('none');
    expect(icon.getAttribute('aria-current')).toBeNull();
    // raised by hand, the chat shows: the OK is the amber dot in the head
    fireEvent.click(icon);
    expect(await screen.findByText('a teammate chat')).toBeTruthy();
  });

  it('a phone widened to 780, still a phone until 800, keeps the board up when an OK from the owner waits', async () => {
    at(390);
    people(MAYA, QA);
    owners.tasks = { bot: 'bot:qa' };
    okOnTask();
    show('/tasks/eng');
    expect(await screen.findByRole('heading', { name: 'Board' })).toBeTruthy();
    await askRead();
    at(780);
    await act(async () => {});
    expect(document.documentElement.dataset.layout).toBe('cards');
    expect(document.querySelector('.phone')?.getAttribute('data-card')).toBe('none');
  });

  it("on a phone follows each page's own fold as you move between pages, both ways @4857-S3", async () => {
    at(390);
    people(MAYA, QA);
    owners.tasks = { bot: 'bot:qa' };
    owners.finance = { bot: 'bot:qa' };
    localStorage.setItem('tico-next:owner-bar.v1', JSON.stringify({ 'human:maya': { tasks: false, finance: true } }));
    const router = show('/tasks/eng');
    const card = () => document.querySelector('.phone')?.getAttribute('data-card');
    await waitFor(() => expect(card()).toBe('chat'));
    act(() => void router.navigate({ to: '/company/finance' as never }));
    await screen.findByRole('heading', { name: 'Finance' });
    await waitFor(() => expect(card()).toBe('none'));
    act(() => void router.navigate({ to: '/tasks/$pipeline' as never, params: { pipeline: 'eng' } as never }));
    await screen.findByRole('heading', { name: 'Board' });
    await waitFor(() => expect(card()).toBe('chat'));
  });

  it("on a phone sets the card again moving from one pipeline's board to another's, one page in the fold @4857-S3", async () => {
    at(390);
    people(MAYA, QA);
    owners.tasks = { bot: 'bot:qa' };
    localStorage.setItem('tico-next:owner-bar.v1', JSON.stringify({ 'human:maya': { tasks: false } }));
    const router = show('/tasks/eng');
    const lip = (name: string) => document.querySelector(`.tabbar button[aria-label="${name}"]`)!;
    const card = () => document.querySelector('.phone')?.getAttribute('data-card');
    await waitFor(() => expect(card()).toBe('chat'));
    // ≡ up over Tico's card: the fold stays as it was
    fireEvent.click(lip('Tico'));
    fireEvent.click(lip('Menu'));
    await waitFor(() => expect(document.querySelector('.phone')?.getAttribute('data-card')).toBe('menu'));
    act(() => void router.navigate({ to: '/tasks/$pipeline' as never, params: { pipeline: 'ops' } as never }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/ops'));
    await waitFor(() => expect(card()).toBe('chat'));
  });

  it('on a phone sets the card again when only the search of the address changes @4857-S3', async () => {
    at(390);
    people(MAYA, QA);
    owners.tasks = { bot: 'bot:qa' };
    localStorage.setItem('tico-next:owner-bar.v1', JSON.stringify({ 'human:maya': { tasks: false } }));
    const router = show('/tasks/eng');
    const lip = (name: string) => document.querySelector(`.tabbar button[aria-label="${name}"]`)!;
    const card = () => document.querySelector('.phone')?.getAttribute('data-card');
    await waitFor(() => expect(card()).toBe('chat'));
    // ≡ up over Tico's card: the fold stays as it was
    fireEvent.click(lip('Tico'));
    fireEvent.click(lip('Menu'));
    await waitFor(() => expect(document.querySelector('.phone')?.getAttribute('data-card')).toBe('menu'));
    act(() => void router.navigate({ to: '/tasks/$pipeline' as never, params: { pipeline: 'eng' } as never, search: { view: 'list' } as never }));
    await waitFor(() => expect(router.state.location.searchStr).toContain('view=list'));
    await waitFor(() => expect(card()).toBe('chat'));
  });

  it('on a phone sets the card again on every page change, when both pages keep the same fold @4857-S3', async () => {
    at(390);
    people(MAYA, QA);
    owners.tasks = { bot: 'bot:qa' };
    owners.finance = { bot: 'bot:qa' };
    localStorage.setItem('tico-next:owner-bar.v1', JSON.stringify({ 'human:maya': { tasks: false, finance: false } }));
    const router = show('/tasks/eng');
    const lip = (name: string) => document.querySelector(`.tabbar button[aria-label="${name}"]`)!;
    const card = () => document.querySelector('.phone')?.getAttribute('data-card');
    await waitFor(() => expect(card()).toBe('chat'));
    // ≡ up over Tico's card: the fold stays as it was
    fireEvent.click(lip('Tico'));
    fireEvent.click(lip('Menu'));
    await waitFor(() => expect(document.querySelector('.phone')?.getAttribute('data-card')).toBe('menu'));
    act(() => void router.navigate({ to: '/company/finance' as never }));
    await screen.findByRole('heading', { name: 'Finance' });
    await waitFor(() => expect(card()).toBe('chat'));
  });

});

describe('the landing address', () => {
  function land(at: string) {
    const home = landingRoute.update({ getParentRoute: () => root, id: '/', path: '/' } as never);
    const tasks = createRoute({ getParentRoute: () => root, path: '/tasks/', component: () => <main className="pane page"><h1>Tasks</h1></main> });
    const team = createRoute({ getParentRoute: () => root, path: '/team/', component: () => null });
    const router = createRouter({ routeTree: root.addChildren([home as never, tasks, team]), context: { queryClient }, history: createMemoryHistory({ initialEntries: [at] }) });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    return router;
  }

  const phone = (w: number) =>
    act(() => {
      Object.defineProperty(window, 'innerWidth', { value: w, configurable: true });
      window.dispatchEvent(new Event('resize'));
    });
  afterEach(() => phone(1024));

  it('on a computer lands on the Assistant across the stage; an old team link (?team=) goes to Team with it', async () => {
    const router = land('/');
    await screen.findByRole('navigation', { name: 'Main' });
    expect(router.state.location.pathname).toBe('/');
    expect(document.querySelector('.desk-tico')?.hasAttribute('hidden')).toBe(false);
    expect(document.querySelector('.desk-ws')).toBeNull();
    cleanup();
    const linked = land('/?team=eng&add=pick');
    await waitFor(() => expect(linked.state.location.pathname).toBe('/team'));
    expect(linked.state.location.search).toEqual({ team: 'eng', add: 'pick' });
    expect(await screen.findByRole('complementary', { name: 'Team' })).toBeTruthy();
  });

  it('narrowed to a phone with the root open, lands on Tasks as a phone does', async () => {
    queryClient.setQueryData(['pipelines'], [{ id: 'eng', name: 'Engineering', stages: [] }]);
    const router = land('/');
    await screen.findByRole('navigation', { name: 'Main' });
    phone(390);
    expect(await screen.findByRole('heading', { name: 'Tasks', level: 1 })).toBeTruthy();
    expect(router.state.location.pathname).toBe('/tasks');
  });

  it('on a phone lands on Tasks (Needs you on top), with no Start page between', async () => {
    phone(390);
    queryClient.setQueryData(['pipelines'], [{ id: 'eng', name: 'Engineering', stages: [] }]);
    const router = land('/');
    expect(await screen.findByRole('heading', { name: 'Tasks', level: 1 })).toBeTruthy();
    expect(router.state.location.pathname).toBe('/tasks');
    expect(router.state.location.search).toEqual({});
  });

  it('on a phone, while setup is owed, lands on Tasks with the first run in Tico’s sheet, not the address @s1154', async () => {
    phone(390);
    queryClient.setQueryData(['pipelines'], [{ id: 'eng', name: 'Engineering', stages: [] }]);
    gate.setup = true;
    const router = land('/?setup=path');
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks'));
    expect(router.state.location.search).toEqual({});
  });
});

describe('a task over the page', () => {
  it('draws the task modal over the page the address names, the page still drawn under it, and nothing over a page without one', async () => {
    const router = show('/tasks/eng?task=7&list=eng');
    expect(await screen.findByRole('heading', { name: 'Board' })).toBeTruthy();
    expect(await screen.findByText('task modal')).toBeTruthy();
    await act(() => router.navigate({ to: '/calendar' }));
    expect(await screen.findByRole('heading', { name: 'Calendar page' })).toBeTruthy();
    expect(screen.queryByText('task modal')).toBeNull();
  });

  it('a task that fails to draw fails alone: the page stays under it, and Close takes the task off the address', async () => {
    taskModal.broken = true;
    onTestFinished(() => void (taskModal.broken = false));
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const router = show('/tasks/eng?task=7&list=eng');
    const failed = await screen.findByRole('dialog', { name: 'This task did not load' });
    expect(screen.getByRole('heading', { name: 'Board', hidden: true })).toBeTruthy(); // under the dialog
    fireEvent.click(within(failed).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty('task'));
    expect(screen.getByRole('heading', { name: 'Board' })).toBeTruthy();
  });
});

describe('Needs you’s read, from the menu', () => {
  const reads = () => queryClient.getQueryState(['flow'])?.dataUpdatedAt ?? 0;
  const wide = (w: number) =>
    act(() => {
      Object.defineProperty(window, 'innerWidth', { value: w, configurable: true });
      window.dispatchEvent(new Event('resize'));
    });
  // Tico open beside the page (its head's strip reads the list; a stand-in here): Tico folded, its bar reads it to
  // draw your turn (below)
  beforeEach(() => wide(1440));
  afterEach(() => wide(1024));
  it('is not read on a page that marks no task, the menu reading its count alone', async () => {
    show('/calendar');
    await screen.findByRole('heading', { name: 'Calendar page' });
    await waitFor(() => expect(queryClient.getQueryState(['flow', 'count'])?.status).toBe('success'));
    expect(reads()).toBe(0);
  });

  it('a new read of it, or the row held in it, does not draw the shell again', async () => {
    queryClient.setQueryData(['flow'], { count: 0, items: [] });
    show('/tasks/eng');
    await screen.findByRole('heading', { name: 'Board' });
    await waitFor(() => expect(queryClient.getQueryState(['flow', 'count'])?.status).toBe('success'));
    // TanStack hands a read to the shell on the next timer (notifyManager), so a microtask is not enough on either side:
    // the shell's other reads (the page owners, who is signed in) all in (the directory, never answered here, aside) and
    // drawn before the count, else one is counted as a draw (537 for 536); and the reads below drawn before it is read
    // again, else a redraw they cause lands after the check and it passes. A read drawn in that turn can start others
    // (the page owners and pipelines wait for who is signed in), and one that starts and ends inside a turn is never seen
    // fetching but still draws on the next, so it is quiet only after a whole turn that fetches nothing and draws nothing
    const drawn = () => act(() => new Promise<void>((done) => setTimeout(done, 0)));
    const fetching = () => queryClient.isFetching({ predicate: (q) => q.queryKey[0] !== 'directory' });
    // a shell that never goes quiet (a render loop) fails here by name, not as the test's timeout
    const quiet = async () => {
      await waitFor(() => expect(fetching()).toBe(0));
      const seen = shellDraws.n;
      await drawn();
      return fetching() === 0 && shellDraws.n === seen;
    };
    let settled = false;
    for (let turn = 0; turn < 20 && !settled; turn++) settled = await quiet();
    expect(settled, 'the shell drew or read something in each of 20 timer turns').toBe(true);
    const before = shellDraws.n;
    // a new read, and the row the person is on in Needs you on Tasks
    for (let i = 1; i <= 3; i++) act(() => void queryClient.setQueryData(['flow'], { count: i, items: [], task_ids: [`t${i}`] }));
    act(() => holdRow('t1'));
    act(() => holdRow(null));
    await drawn();
    expect(shellDraws.n).toBe(before);
  });

  it('is not read by the shell where tasks carry the Dot either (Tasks with a task over it, a board): the count names their tasks', async () => {
    const counted = () => queryClient.getQueryCache().find({ queryKey: ['flow', 'count'], exact: true });
    for (const at of ['/tasks?task=x1', '/tasks/eng']) {
      queryClient.removeQueries({ queryKey: ['flow'], exact: true });
      queryClient.setQueryData(['flow', 'count'], { count: 4, wakeAt: null, taskIds: ['x1'] });
      show(at);
      await waitFor(() => expect(counted()?.getObserversCount()).toBeGreaterThan(0));
      // only looked at where it is already read (the menu's count beside it), never read for itself
      const list = queryClient.getQueryCache().find({ queryKey: ['flow'], exact: true });
      expect([list?.isActive() ?? false, reads()]).toEqual([false, 0]);
      cleanup();
    }
  });
  // Tico is never folded on the desk (the chat-first desktop): what waits on you is Tasks' count in the strip, and an
  // asking teammate's mark in the Team column; the folded bar (J1c) is gone with the sheets
});

describe('the desktop app', () => {
  it('hears who is signed in, the Inbox count for the badge (following it), and the files origin', async () => {
    const t = fakeDesktop();
    const inbox = (main: number) => ({ main, hidden: 0, snoozed: 0, capped: false, lanes: { tasks: main, threads: 0, mail: 0 }, mail_status: 'unconfigured' });
    queryClient.setQueryData(['inbox-count'], inbox(4));
    show('/');
    await waitFor(() => expect(t.companies.reportSelf).toHaveBeenCalledWith({ name: 'Fernhill', email: 'maya@example.com', signedOut: false }));
    await waitFor(() => expect(t.setBadge).toHaveBeenLastCalledWith(4));
    expect(t.setFilesOrigin).toHaveBeenCalledWith('https://files.example.com');
    act(() => {
      queryClient.setQueryData(['inbox-count'], inbox(9));
    });
    await waitFor(() => expect(t.setBadge).toHaveBeenLastCalledWith(9));
    act(() => {
      queryClient.setQueryData(['inbox-count'], inbox(0));
    });
    await waitFor(() => expect(t.setBadge).toHaveBeenLastCalledWith(0));
    expect(t.companies.reportSelf).toHaveBeenCalledTimes(1);
  });

  it('signed out: the badge clears and the company row keeps its name and email, marked signed out', async () => {
    const t = fakeDesktop();
    gate.screen = 'signin';
    show('/');
    expect(await screen.findByText('start: signin')).toBeTruthy();
    await waitFor(() => expect(t.companies.reportSelf).toHaveBeenCalledWith({ name: 'Fernhill', email: 'maya@example.com', signedOut: true }));
    expect(t.setBadge).toHaveBeenCalledWith(0);
    expect(t.setBadge).not.toHaveBeenCalledWith(4);
  });

  it('hears that a call is live, so an update waits for it', async () => {
    const t = fakeDesktop();
    call.phase = 'live';
    try {
      show('/');
      await waitFor(() => expect(t.reportCall).toHaveBeenCalledWith(true));
    } finally {
      call.phase = 'idle';
    }
  });

  it('loads the call bar only while a call is on: the first load carries the shell alone', async () => {
    show('/');
    await screen.findByRole('navigation', { name: 'Main' });
    expect(screen.queryByText('call bar')).toBeNull();
    call.phase = 'live';
    try {
      show('/');
      expect(await screen.findByText('call bar')).toBeTruthy();
    } finally {
      call.phase = 'idle';
    }
  });

  it('the title bar shows every company the app holds: this one named, another’s mark switches the window, + adds one @s1160', async () => {
    const t = fakeDesktop();
    show('/');
    await waitFor(() => expect(t.companies.list).toHaveBeenCalled());
    const title = document.querySelector<HTMLElement>('.shell-title')!;
    const row = within(title).getByRole('group', { name: 'Companies' });
    const other = await within(row).findByRole('button', { name: 'Okafor Garden Tours' });
    expect(other.textContent).toBe('O'); // its mark alone, with the Flow mark while something waits there
    expect(within(other).getByRole('img', { name: 'Waits on you' })).toBeTruthy();
    expect(row.querySelector('.shell-co-name')?.textContent).toBe('Fernhill');
    expect(within(row).getByRole('button', { name: 'Fernhill settings' })).toBeTruthy();
    fireEvent.click(other);
    expect(vi.mocked(run)).toHaveBeenCalledWith('shell.switchCompany', { id: 'c2' }, { via: 'click' });
    await waitFor(() => expect(t.companies.switchTo).toHaveBeenCalledWith('c2'));
    fireEvent.click(within(row).getByRole('button', { name: 'Add company' }));
    expect(vi.mocked(run)).toHaveBeenCalledWith('shell.addCompany', {}, { via: 'click' });
  });

  it('in a browser, the title bar holds this company only, with no Add company @s1160', async () => {
    show('/');
    await screen.findByRole('navigation', { name: 'Main' });
    const row = within(document.querySelector<HTMLElement>('.shell-title')!).getByRole('group', { name: 'Companies' });
    // the company's name (and whether you may open its settings) come with the config, which may land after the menu
    await waitFor(() => expect(row.querySelector('.shell-co-name')?.textContent).toBe('Fernhill'));
    expect(within(row).queryAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual(['Fernhill settings']);
    expect(within(row).queryByRole('button', { name: 'Add company' })).toBeNull();
  });

  it('in a browser, nothing is reported and nothing breaks', async () => {
    show('/');
    expect(await screen.findByRole('navigation', { name: 'Main' })).toBeTruthy();
  });
});

describe('a page that fails', () => {
  let quiet: MockInstance[] = [];
  beforeEach(() => {
    vi.mocked(reportError).mockClear();
    quiet = [vi.spyOn(console, 'error').mockImplementation(() => {}), vi.spyOn(console, 'warn').mockImplementation(() => {})];
  });
  afterEach(() => quiet.forEach((q) => q.mockRestore()));
  /** One page under a menu, drawn by a router with the app's own fault for a page. */
  function draw(component: () => ReactNode, loader?: () => void) {
    const top = createRootRoute({
      component: () => (
        <>
          <nav aria-label="Main">menu</nav>
          <Outlet />
        </>
      ),
    });
    const page = createRoute({ getParentRoute: () => top, path: '/', component, loader });
    const router = createRouter({
      routeTree: top.addChildren([page]),
      history: createMemoryHistory({ initialEntries: ['/'] }),
      defaultErrorComponent: appRouter.options.defaultErrorComponent,
    });
    render(
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    return screen.findByRole('main', { name: 'This page' });
  }

  it('shows its fault in the page’s place when it breaks while drawing; the menu stays, and Try again draws it again', async () => {
    let broken = true;
    const main = await draw(() => {
      if (broken) throw new TypeError('d.toISOString is not a function');
      return <h1>Routines</h1>;
    });
    // the app's own error: reading again by itself would not help, so Try again
    expect(within(main).getByText("This page didn't load · app error")).toBeTruthy();
    expect(screen.getByRole('navigation', { name: 'Main' })).toBeTruthy();
    expect(vi.mocked(reportError)).toHaveBeenCalledWith(expect.any(TypeError), { source: 'page_fault', route: '/' });
    broken = false;
    fireEvent.click(within(main).getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('heading', { name: 'Routines' })).toBeTruthy();
    expect(screen.queryByText("This page didn't load · app error")).toBeNull();
  });

  it('shows no access, without Try again, when the server refuses it', async () => {
    const main = await draw(
      () => <h1>Finance</h1>,
      () => {
        throw new ApiError(403, 'forbidden', 'Not yours');
      },
    );
    expect(within(main).queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(within(main).queryByText(/didn't load/)).toBeNull();
    expect(vi.mocked(reportError)).not.toHaveBeenCalled();
  });
});

describe('the browser tab’s title', () => {
  it('names the open page when its route draws, and when its head renames it; streamed words do not re-read it', async () => {
    function Shell() {
      useTabTitle();
      return <Outlet />;
    }
    const top = createRootRoute({ component: Shell });
    const routes = ['Finance', 'Strategy'].map((name) =>
      createRoute({ getParentRoute: () => top, path: `/${name.toLowerCase()}`, component: () => <main className="pane page"><h1>{name}</h1></main> }),
    );
    const router = createRouter({ routeTree: top.addChildren(routes), history: createMemoryHistory({ initialEntries: ['/finance'] }) });
    render(<RouterProvider router={router} />);
    await waitFor(() => expect(document.title).toBe('Finance - Tico'));
    await act(() => router.navigate({ to: '/strategy' as never }));
    await waitFor(() => expect(document.title).toBe('Strategy - Tico'));
    // a word streamed into the page changes nothing; a rename in the head says so
    const h1 = screen.getByRole('heading', { name: 'Strategy' });
    act(() => void (h1.textContent = 'Plan'));
    expect(document.title).toBe('Strategy - Tico');
    act(() => showPageName('Plan'));
    expect(document.title).toBe('Plan - Tico');
  });

  it('is plain Tico with no page name, and never uses a middle dot', () => {
    expect(tabTitle('')).toBe('Tico');
    expect(tabTitle('Tasks')).toBe('Tasks - Tico');
    expect(tabTitle('Tasks')).not.toContain('·');
  });
});

describe('Recent views in the top bar', () => {
  afterEach(() => forgetRecentViews());

  it('lists each page opened before this one, newest first, once each, as last seen; an address that only passes on is none', async () => {
    forgetRecentViews();
    hops['9'] = '/company/finance';
    people(MAYA);
    const router = show('/calendar');
    const stood = (href: string) => vi.waitFor(() => expect(readRecentViews('Fernhill\u0000human:maya')[0]?.to).toBe(href), { timeout: 3000 });
    await stood('/calendar');
    await act(() => router.navigate({ to: '/company/finance', search: { tab: 'bills' } as never }));
    await stood('/company/finance?tab=bills');
    await act(() => router.navigate({ to: '/needs-you' }));
    await stood('/needs-you');
    // the board's filters changed: the same row, at the top again, with the filters it had last
    await act(() => router.navigate({ to: '/company/finance', search: { tab: 'cash' } as never }));
    await stood('/company/finance?tab=cash');
    // an old task address passing on to a page is not a view of its own
    await act(() => router.navigate({ to: '/task/$task', params: { task: '9' } }));
    await vi.waitFor(() => expect(router.state.location.pathname).toBe('/company/finance'));
    await act(() => router.navigate({ to: '/' }));
    await act(() => router.navigate({ to: '/needs-you' }));
    await stood('/needs-you');

    fireEvent.click(screen.getByRole('button', { name: 'Recent views' }));
    const rows = within(await screen.findByRole('menu', { name: 'Recent views' })).getAllByRole('menuitem');
    expect(rows.map((r) => r.getAttribute('title'))).toEqual(['Company › Finance', 'Calendar › Calendar page']);
    // the page it passed on to is a view: Finance as it was landed on
    expect(rows[0]?.getAttribute('href')).toBe('/company/finance');
    delete hops['9'];
  });

  const ME = 'Fernhill\u0000human:maya';
  const tos = () => readRecentViews(ME).map((r) => r.to);

  it('keeps each page that opened, however soon the person moves on, and no address that only passed on', async () => {
    hops['9'] = '/company/finance';
    people(MAYA);
    const router = show('/calendar');
    await screen.findByRole('heading', { name: 'Calendar page' });
    // each page drawn, then left at once
    await act(() => router.navigate({ to: '/company/finance' }));
    await screen.findByRole('heading', { name: 'Finance' });
    await act(() => router.navigate({ to: '/task/$task', params: { task: '9' } }));
    await act(() => router.navigate({ to: '/needs-you' }));
    await screen.findByRole('heading', { name: 'Needs you page' });
    await act(() => router.navigate({ to: '/calendar' }));
    await screen.findByRole('heading', { name: 'Calendar page' });
    expect(tos()).toEqual(['/calendar', '/needs-you', '/company/finance']);
  });

  it('keeps what was saved through a reload whose company is still being read', async () => {
    let tell!: () => void;
    config.held = new Promise<void>((r) => (tell = r));
    localStorage.setItem(
      'tico-next:recent-views.v1',
      JSON.stringify({ v: 1, who: ME, rows: [
        { key: 'page:/needs-you', to: '/needs-you', trail: ['Needs you'] },
        { key: 'page:/company/finance', to: '/company/finance', trail: ['Company', 'Finance'] },
      ] }),
    );
    people(MAYA);
    show('/calendar');
    await screen.findByRole('heading', { name: 'Calendar page' });
    // long enough for any write the page would make
    await act(() => new Promise((r) => setTimeout(r, 600)));
    expect(tos()).toEqual(['/needs-you', '/company/finance']);
    await act(async () => tell());
    await vi.waitFor(() => expect(tos()).toEqual(['/calendar', '/needs-you', '/company/finance']));
  });

  it('keeps a page that failed to load out of the list, and lists it once it loads', async () => {
    risk.fails = 99;
    people(MAYA);
    const router = show('/calendar');
    await vi.waitFor(() => expect(tos()).toEqual(['/calendar']));
    await act(() => router.navigate({ to: '/company/risk' }));
    await screen.findByText(/didn.t load/);
    await act(() => new Promise((r) => setTimeout(r, 600)));
    expect(tos()).toEqual(['/calendar']);
    // read again (by itself once the server is back, or Try again), it draws
    risk.fails = 0;
    await act(() => router.invalidate());
    await screen.findByRole('heading', { name: 'Risk' });
    await vi.waitFor(() => expect(tos()).toEqual(['/company/risk', '/calendar']));
  });
});
