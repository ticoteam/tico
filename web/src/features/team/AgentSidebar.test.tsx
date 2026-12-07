// The app's boot order: every action registered before a page imports its feature's actions (a cycle otherwise).
import '@/actions';
import type * as Actions from '@/actions';
import { run } from '@/actions';
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { directoryQuery, queryClient, type Actor } from '@/data';
// eslint-disable-next-line no-restricted-imports -- the test hands the page a stream event, as the shell's startLive does
import { dispatch, installPatchers, resetPatchState } from '@/live/patch';
import { agentsQuery, groupsQuery, openTasksQuery, type AgentFile, type AgentRow, type Group, type LastStop, type SidebarWidget } from './queries';
import { TeamWho } from './TeamWho';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('@/live/follow', () => ({ useFollow: vi.fn() }));
// every action runs as it does in the app; the calls are kept to see which ran
vi.mock('@/actions', async (importOriginal) => {
  const real = await importOriginal<typeof Actions>();
  return { ...real, run: vi.fn(real.run) };
});
const previews = () => vi.mocked(run).mock.calls.filter(([id]) => id === 'files.preview').map(([, input]) => input);

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

const ana: Actor = { id: 'bot:0190-ana', kind: 'agent', name: 'Ana', slug: 'ana' };
const pat: Actor = { id: 'human:p1', kind: 'person', name: 'Pat Doe' };
const actors = [ana, pat];
const byId = Object.fromEntries(actors.flatMap((a) => [[a.id, a], [a.slug ?? a.id.slice(6), a]]));
const groups: Group[] = [{ id: 'g1', name: 'Design', parent: '', lead: 'human:p1', bots: ['0190-ana'], bot_slugs: ['ana'], people: ['p1'], order: 0 }];
const roster: AgentRow[] = [{ id: '0190-ana', slug: 'ana', display_name: 'Ana', revision: 3 } as AgentRow];
const w = (id: string, more: Partial<SidebarWidget> = {}): SidebarWidget => ({ id, hidden: false, height: null, ...more });

/** What Pat may see of Ana's pins: a page, a Needs you card with what waits on Pat, a card that shows Pat nothing. */
const pins = {
  place: 'bot:0190-ana',
  kind: 'bot',
  saved: true,
  can_edit: true,
  pins: [
    { id: 'p1', item: 'page:f1', position: 0, size: 'medium', page: { file_id: 'f1', title: 'Videos by stage', bot: '0190-ana', updated_at: '2026-11-20T10:00:00Z', archived: false, version: 2 } },
    {
      id: 'p2',
      item: 'card:c1',
      position: 1,
      size: 'medium',
      card: { id: 'c1', template: 'needs_you', heading: 'Waiting on Pat', settings: {}, hidden: false, data: { count: 1, items: [{ id: 'q1', kind: 'ask', title: 'Approve the storyboard', task_id: 't9', act: 'ok' }] } },
    },
    { id: 'p3', item: 'card:c2', position: 2, size: 'medium', card: { id: 'c2', template: 'spend', heading: 'Spend', settings: {}, hidden: true, data: null } },
    {
      id: 'p4',
      item: 'card:c3',
      position: 3,
      size: 'medium',
      card: {
        id: 'c3',
        template: 'tasks_by_stage',
        heading: 'Video stages',
        settings: { pipeline: 'videos', agent: '0190-ana', count: 3 },
        hidden: false,
        data: {
          pipeline: 'Videos',
          count: 3,
          stages: [
            {
              id: 'videos-concept',
              name: 'Concept',
              count: 2,
              tasks: [
                { id: 't1', number: 4, pipeline_id: 'videos', title: 'Spring promo', updated_at: '2026-11-20T10:00:00Z' },
                { id: 't2', number: 5, pipeline_id: 'videos', title: 'Beach clean', updated_at: '2026-11-20T10:00:00Z' },
              ],
            },
            { id: 'videos-draft', name: 'Draft', count: 1, tasks: [{ id: 't3', number: 7, pipeline_id: 'videos', title: 'Host intro', updated_at: '2026-11-20T10:00:00Z' }] },
          ],
        },
      },
    },
  ],
};

type Reply = { status?: number; body: unknown } | Promise<never>;
let reads: string[] = [];

/** Ana's page: her sidebar as `widgets` (none: the server's answer without them), an update, a file and the pins.
    `reply` answers a read first when it knows it (`undefined`: the usual answer). */
async function open(widgets?: SidebarWidget[], reply: (url: string) => Reply | undefined = () => undefined) {
  reads = [];
  vi.stubGlobal('fetch', async (url: string) => {
    const u = String(url);
    reads.push(u);
    const own = reply(u);
    if (own instanceof Promise) return own;
    const body = own
      ? own.body
      : u.endsWith('/bots/ana/task-tabs')
        ? { bot: '0190-ana', tabs: [], saved: !!widgets, can_edit: true, personal: false, updated_at: null, updated_by: null, ...(widgets && { widgets }) }
        : u.includes('/api/v2/places/bot%3Aana')
          ? pins
          : u.includes('/api/v2/updates')
            ? { updates: [{ id: 'u1', body: '- Cut the intro', created_at: '2026-11-20T10:00:00Z' }] }
            : u.includes('/bots/ana/files')
              ? { files: [{ id: 'f2', name: 'cut.mp4', last_activity_at: '2026-11-20T10:00:00Z' }], total: 1 }
              : u.includes('/api/v2/groups')
                ? groups
                : u.includes('/api/employees')
                  ? roster
                  : u.includes('/api/runs')
                    ? []
                    : u.includes('/api/v2/tasks')
                      ? { tasks: [] }
                      : {};
    return new Response(JSON.stringify(body), { status: own?.status ?? 200, headers: { 'Content-Type': 'application/json' } });
  });
  // Her open tasks, read before the page draws: the page waits on them, and React holds back what shows once a wait
  // ends for 300ms after its fallback.
  await queryClient.prefetchQuery(openTasksQuery(ana.id));
  const root = createRootRoute({ component: () => <TeamWho who="ana" /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/team/ana'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

/** Ana's pins with one card of `template` showing `data`, pinned as card:c9. */
const cardPins = (template: string, data: unknown) => ({
  ...pins,
  pins: [{ id: 'p9', item: 'card:c9', position: 0, size: 'medium', card: { id: 'c9', template, heading: 'Card', settings: {}, hidden: false, data } }],
});
const pinsReply = (body: unknown) => (u: string) => (u.includes('/api/v2/places/bot%3Aana') ? { body } : undefined);
/** A read of what it holds that has come (the page drew from it). */
const settled = (key: unknown[]) => waitFor(() => expect(queryClient.getQueryState(key)?.status).toBe('success'));

const SECTIONS = ['Latest update', 'Dream', 'Tasks', 'Made recently', 'Videos by stage', 'Waiting on Pat', 'Spend', 'Video stages'];
/** The sidebar's sections in the order they are drawn. */
const order = () => screen.getAllByRole('region').map((r) => r.getAttribute('aria-label') ?? '').filter((n) => SECTIONS.includes(n));

function seed() {
  queryClient.setQueryData(['me'], { id: 'human:p1', email: '', role: 'person', slug: null });
  queryClient.setQueryData(directoryQuery.queryKey, { actors, byId });
  queryClient.setQueryData(groupsQuery.queryKey, groups);
  queryClient.setQueryData(agentsQuery.queryKey, roster);
}
beforeEach(() => {
  queryClient.clear();
  seed();
  vi.mocked(run).mockClear();
});
afterEach(() => vi.unstubAllGlobals());

describe("An agent's own sidebar", () => {
  it.each([
    ['leaves its widgets out', undefined],
    ['answers its default', [w('updates'), w('tasks'), w('files')]],
  ])('draws an agent that arranged nothing as the page always has, when the server %s', async (_, widgets) => {
    await open(widgets);
    await screen.findByRole('region', { name: 'Made recently' });
    expect(order()).toEqual(['Latest update', 'Tasks', 'Made recently']);
  });

  it('draws its widgets in its stored order, leaving out the hidden ones, a set height its most', async () => {
    await open([w('page:f1'), w('files', { height: 120 }), w('card:c1'), w('tasks'), w('updates', { hidden: true })]);
    await screen.findByRole('region', { name: 'Waiting on Pat' });
    expect(order()).toEqual(['Videos by stage', 'Made recently', 'Waiting on Pat', 'Tasks']);
    expect(screen.queryByText('Cut the intro')).toBeNull();
  });

  it('draws a card from what it shows this reader, and nothing for one that shows them nothing', async () => {
    await open([w('card:c1'), w('card:c2'), w('tasks'), w('updates'), w('files')]);
    const card = await screen.findByRole('region', { name: 'Waiting on Pat' });
    expect(within(card).getByText('Approve the storyboard').closest('a')?.getAttribute('href')).toBe('/task/t9');
    await waitFor(() => expect(order()).toEqual(['Waiting on Pat', 'Tasks', 'Latest update', 'Made recently']));
    expect(screen.queryByRole('region', { name: 'Spend' })).toBeNull();
  });

  it('draws none of its pins once a read of them is refused, not the last ones it was shown', async () => {
    let refused = false;
    await open([w('page:f1'), w('card:c1'), w('tasks'), w('updates')], (u) => (refused && u.includes('/api/v2/places/') ? { status: 403, body: { error: { code: 'forbidden', detail: 'No' } } } : undefined));
    await screen.findByRole('region', { name: 'Waiting on Pat' });
    refused = true;
    await act(() => queryClient.invalidateQueries({ queryKey: ['team', 'pins'] }));
    await waitFor(() => expect(order()).toEqual(['Tasks', 'Latest update']));
  });

  it('keeps its dream with its latest update: hidden with it', async () => {
    const dream = { dream: { auto: false, closed_at: null, doing: null, questions: null, reason: null, started_at: '2026-11-20T10:00:00Z', state: 'done', status: 'done', summary: 'Tidied its notes', task: '' } };
    const withDream = (u: string) => (u.includes('/bots/ana/dream') ? { body: dream } : undefined);
    await open([w('updates', { height: 200 }), w('tasks'), w('files')], withDream);
    await screen.findByRole('region', { name: 'Dream' });
    cleanup();
    queryClient.removeQueries({ queryKey: ['team', 'tabs'] });
    await open([w('updates', { hidden: true }), w('tasks'), w('files')], withDream);
    await screen.findByRole('region', { name: 'Made recently' });
    await settled(['team', 'dream', 'ana']);
    expect(order()).toEqual(['Tasks', 'Made recently']);
  });

  it('reads a pinned page by an address that changes with each version', async () => {
    await open([w('page:f1'), w('tasks')]);
    await screen.findByRole('region', { name: 'Videos by stage' });
    await waitFor(() => expect(reads).toContain('/api/v2/files/f1?v=2'));
    expect(reads).not.toContain('/api/v2/files/f1');
  });

  it('draws its first three pinned pages live and any after them as their rows', async () => {
    const page = (n: number) => ({ id: `p${n}`, item: `page:f${n}`, position: n, size: 'medium', page: { file_id: `f${n}`, title: `Page ${n}`, bot: '0190-ana', updated_at: '2026-11-20T10:00:00Z', archived: false } });
    await open([1, 2, 3, 4].map((n) => w(`page:f${n}`)), pinsReply({ ...pins, pins: [1, 2, 3, 4].map(page) }));
    const fourth = await screen.findByRole('region', { name: 'Page 4' });
    expect(within(fourth).getByRole('link').getAttribute('href')).toBe('/library/files?file=f4');
    await waitFor(() => expect(reads.filter((u) => u.startsWith('/api/v2/files/')).map((u) => u.split('?')[0])).toEqual(['/api/v2/files/f1', '/api/v2/files/f2', '/api/v2/files/f3']));
  });

  it('runs a pinned page as a widget: its small card view, live from the signed address its pin carries', async () => {
    queryClient.setQueryData(['config'], { visual_origin: 'https://visuals.acme.example' });
    const live = (v: number) => ({ ...pins, pins: [{ ...pins.pins[0], page: { ...pins.pins[0]?.page, version: v, src: `https://visuals.acme.example/visuals/tok${v}` } }] });
    await open([w('page:f1'), w('tasks')], pinsReply(live(2)));
    const card = await screen.findByRole('region', { name: 'Videos by stage' });
    const frame = await waitFor(() => within(card).getByTitle('Videos by stage') as HTMLIFrameElement);
    expect(frame.getAttribute('src')).toBe('https://visuals.acme.example/visuals/tok2#tico-view=card&tico-size=small');
    expect(reads.filter((u) => u.startsWith('/api/v2/files/'))).toEqual([]); // live: neither its text nor its facts are read
    // a new version: the pin's next read carries its address, and the widget runs it
    queryClient.setQueryData(['team', 'pins', 'ana'], live(3));
    await waitFor(() => expect(within(card).getByTitle('Videos by stage').getAttribute('src')).toBe('https://visuals.acme.example/visuals/tok3#tico-view=card&tico-size=small'));
  });

  it('opens a latest page from its row in Files in a new tab, never its download', async () => {
    await open([w('card:c9'), w('tasks')], pinsReply(cardPins('latest_pages', { pages: [{ file_id: 'f7', title: 'Q3 plan', updated_at: '2026-11-20T10:00:00Z' }] })));
    const link = (await screen.findByText('Q3 plan')).closest('a') as HTMLAnchorElement;
    expect([link.getAttribute('href'), link.target, link.rel]).toEqual(['/library/files?file=f7', '_blank', 'noreferrer']);
    expect(fireEvent.click(link)).toBe(true); // a plain click is the browser's: the new tab, not a preview over the page
    expect(previews()).toEqual([]);
  });

  it('opens a pinned page full screen at the version it shows', async () => {
    await open([w('page:f1'), w('tasks')]);
    const card = await screen.findByRole('region', { name: 'Videos by stage' });
    fireEvent.click(await within(card).findByRole('button', { name: 'Videos by stage' }));
    expect(previews()).toEqual([{ file: 'f1', version: 2 }]);
  });

  it('draws the default sidebar and none of its pins once a read of its layout is refused', async () => {
    let refused = false;
    const layout = { bot: '0190-ana', tabs: [], widgets: [w('page:f1'), w('tasks'), w('updates')], saved: true, can_edit: true, personal: false, updated_at: null, updated_by: null };
    await open(undefined, (u) => (u.endsWith('/bots/ana/task-tabs') ? (refused ? { status: 403, body: { error: { code: 'forbidden', detail: 'No' } } } : { body: layout }) : undefined));
    await screen.findByRole('region', { name: 'Videos by stage' });
    refused = true;
    await act(() => queryClient.invalidateQueries({ queryKey: ['team', 'tabs'] }));
    await waitFor(() => expect(order()).toEqual(['Latest update', 'Tasks', 'Made recently']));
    expect(screen.queryByRole('region', { name: 'Videos by stage' })).toBeNull();
  });

  it('says Nothing yet when everything it has is hidden and it has no pins this reader may see', async () => {
    await open([w('updates', { hidden: true }), w('tasks', { hidden: true }), w('files', { hidden: true })]);
    expect(await screen.findByText('Nothing yet')).toBeTruthy();
  });

  it('says its page did not load, with Try again, when its pins could not be read and it has nothing else', async () => {
    const empty = (u: string) => (u.includes('/api/v2/updates') ? { body: { updates: [] } } : u.includes('/bots/ana/files') ? { body: { files: [], total: 0 } } : undefined);
    let down = true;
    await open([w('page:f1')], (u) => (u.includes('/api/v2/places/') && down ? { status: 409, body: { error: { code: 'refused', detail: 'refused' } } } : empty(u)));
    const retry = await screen.findByRole('button', { name: 'Try again' });
    expect(screen.queryByText('Nothing yet')).toBeNull();
    down = false;
    fireEvent.click(retry);
    expect(await screen.findByRole('region', { name: 'Videos by stage' })).toBeTruthy();
  });

  it('draws tasks by stage: each stage and its count, then its tasks, each opening its task', async () => {
    await open([w('card:c3'), w('tasks'), w('updates'), w('files')]);
    const card = await screen.findByRole('region', { name: 'Video stages' });
    expect([...card.querySelectorAll('.stage-fold')].map((s) => s.textContent)).toEqual(['Concept2', 'Draft1']);
    const href = (title: string) => within(card).getByText(title).closest('a')?.getAttribute('href');
    expect([href('Spring promo'), href('Beach clean'), href('Host intro')]).toEqual(['/tasks/videos/4', '/tasks/videos/5', '/tasks/videos/7']);
    await waitFor(() => expect(order()).toEqual(['Video stages', 'Tasks', 'Latest update', 'Made recently']));
  });
});

describe("An agent's Tools", () => {
  const tool = (o: Record<string, unknown> = {}) => ({
    slug: 'raygun',
    name: 'Raygun',
    origin: 'vendor',
    category: 'engineering',
    note: 'Crash triage',
    listed: true,
    access: 'proxy',
    uses: 12,
    last_used_at: null,
    built: false,
    ...o,
  });
  const rows = [tool(), tool({ slug: 'churn-report', name: 'Churn report', origin: 'built', note: '', listed: false, access: 'none', uses: 3, built: true })];
  const found = [
    { slug: 'stripe', name: 'Stripe', origin: 'vendor', summary: 'Payments' },
    { slug: 'raygun', name: 'Raygun', origin: 'vendor', summary: 'Crash reports' },
  ];

  it('lists what it uses each tool for, how a run gets it and its uses, marks what it built, and adds and removes', async () => {
    await open([w('updates'), w('tasks'), w('files'), w('tools')], (u) =>
      u.endsWith('/bots/ana/tool-guides')
        ? { body: { bot: '0190-ana', tool_guides: rows, next: null } }
        : u.includes('/api/v2/tool-guides?')
          ? { body: { tool_guides: found, next: null } }
          : u.includes('/bots/ana/tool-guides/')
            ? { body: {} }
            : undefined,
    );
    const tools = await screen.findByRole('region', { name: 'Tools' });
    expect(within(tools).getByText('Crash triage')).toBeTruthy();
    expect(within(tools).getByRole('img', { name: 'Tico holds the key' })).toBeTruthy();
    expect(within(tools).getByRole('img', { name: 'Built by Ana' })).toBeTruthy();
    expect(within(tools).getByText('Raygun').closest('a')?.getAttribute('href')).toBe('/library/tools?tool=vendor%3Araygun');
    expect(within(tools).getByText('Churn report').closest('a')?.getAttribute('href')).toBe('/library/tools?tool=built%3Achurn-report');
    // one it used but never listed has nothing to take off
    expect(within(tools).queryByRole('button', { name: 'Remove Churn report' })).toBeNull();
    fireEvent.click(within(tools).getByRole('button', { name: 'Remove Raygun' }));
    await waitFor(() => expect(reads).toContain('/api/v2/bots/ana/tool-guides/raygun'));
    fireEvent.click(within(tools).getByRole('button', { name: 'Add tool' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add a tool to Ana' });
    fireEvent.click(await within(dialog).findByRole('option', { name: /^Stripe/ }));
    expect(within(dialog).queryByRole('option', { name: /^Raygun/ })).toBeNull(); // listed already
    fireEvent.change(within(dialog).getByLabelText('Used for'), { target: { value: 'Refunds' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(reads).toContain('/api/v2/bots/ana/tool-guides/stripe'));
  });

  it('Add tool: more tools that fail to load and may pass keep the ones found and More to press again, beside why', async () => {
    await open([w('tools')], (u) =>
      u.endsWith('/bots/ana/tool-guides')
        ? { body: { bot: '0190-ana', tool_guides: rows, next: null } }
        : u.includes('/api/v2/tool-guides?') && u.includes('cursor=c2')
          ? { status: 500, body: { error: { code: 'internal', detail: 'No.' } } }
          : u.includes('/api/v2/tool-guides?')
            ? { body: { tool_guides: found, next: 'c2' } }
            : undefined,
    );
    const tools = await screen.findByRole('region', { name: 'Tools' });
    fireEvent.click(within(tools).getByRole('button', { name: 'Add tool' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add a tool to Ana' });
    expect(await within(dialog).findByRole('option', { name: /^Stripe/ })).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: 'More' }));
    await waitFor(() => expect(reads.some((u) => u.includes('cursor=c2'))).toBe(true));
    await waitFor(() => expect((within(dialog).getByRole('button', { name: 'More' }) as HTMLButtonElement).disabled).toBe(false));
    expect(within(dialog).getByRole('option', { name: /^Stripe/ })).toBeTruthy();
    expect(within(dialog).getByText("Search didn't load · server error")).toBeTruthy();
  });
});

const file = (over: Partial<AgentFile>): AgentFile =>
  ({
    id: 'f1',
    bot: '0190-ana',
    kind: 'document',
    library_kind: 'document',
    locator: 'stored',
    title: 'notes/plan.md',
    name: 'plan.md',
    open: { type: 'tico', url: '/api/v2/files/f1' },
    last_activity_at: '2026-11-18T10:00:00Z',
    scope: 'bot',
    state: 'ok',
    synced: true,
    version: 1,
    working: false,
    ...over,
  }) as AgentFile;
const filesPage = (files: AgentFile[], total: number | null = files.length) => ({ body: { bot: '0190-ana', files, total, has_more: false, next_cursor: null, can_manage: true } });
const still = file({ id: 'i1', kind: 'image', title: 'Frame 2', name: 'frame-2.png', thumb_blob_id: 'b1', task_id: 't7', task_title: 'Beach clean' });

describe("An agent's files @s614", () => {
  it('shows the three newest, then all of them; a stored file opens over the page, a link in a new tab', async () => {
    const files = ['a', 'b', 'c', 'd', 'e'].map((x, i) => file({ id: `f${i}`, title: `${x}.md`, name: `${x}.md`, open: { type: 'tico', url: `/api/v2/files/f${i}` } }));
    files[4] = file({ id: 'f4', locator: 'remote_link', title: 'Brief', name: null, open: { type: 'external', url: 'https://example.com/brief' } });
    await open(undefined, (u) => (u.includes('/bots/ana/files') ? filesPage(files) : undefined));
    const section = await screen.findByRole('region', { name: 'Made recently' });
    await waitFor(() => expect(section.querySelectorAll('.row')).toHaveLength(3));
    const first = within(section).getByTitle('a.md');
    expect(first.getAttribute('href')).toBe('/api/v2/files/f0');
    expect(fireEvent.click(first)).toBe(false);
    expect(fireEvent.click(first, { metaKey: true })).toBe(true);
    fireEvent.click(within(section).getByRole('button', { name: '2 more' }));
    expect(section.querySelectorAll('.row')).toHaveLength(5);
    const link = within(section).getByTitle('Brief');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(fireEvent.click(link)).toBe(true);
  });

  it('searches its files on the server', async () => {
    await open(undefined, (u) => {
      if (!u.includes('/bots/ana/files')) return undefined;
      return filesPage(u.includes('q=') ? [file({ id: 'f9', title: 'note-9.md', name: 'note-9.md' })] : ['a', 'b', 'c', 'd'].map((x, i) => file({ id: `f${i}`, title: `${x}.md`, name: `${x}.md` })));
    });
    const section = await screen.findByRole('region', { name: 'Made recently' });
    fireEvent.click(await within(section).findByRole('button', { name: 'Search files' }));
    fireEvent.change(within(section).getByRole('textbox', { name: 'Search files' }), { target: { value: 'notes' } });
    expect(await within(section).findByTitle('note-9.md')).toBeTruthy();
    expect(reads.some((u) => u.includes('/bots/ana/files') && u.includes('q=notes'))).toBe(true);
  });

  it('draws its pictures and videos without waiting on its whole file list', async () => {
    // its whole list never answers
    await open(undefined, (u) => (u.includes('/bots/ana/files') ? (u.includes('media=true') ? filesPage([still], null) : new Promise<never>(() => {})) : undefined));
    const section = await screen.findByRole('region', { name: 'Made recently' });
    const tiles = within(await within(section).findByRole('list', { name: 'Pictures and videos' })).getAllByRole('button');
    expect(tiles.map((b) => b.getAttribute('aria-label'))).toEqual(['Frame 2']);
    expect(queryClient.getQueryState(['team', 'files', 'ana'])?.status).toBe('pending');
  });

  it('shows its first picture as it is made, and drops the section when its last one goes', async () => {
    let now: AgentFile[] = [];
    const empty = (u: string) => (u.includes('/api/v2/updates') ? { body: { updates: [] } } : undefined);
    installPatchers();
    resetPatchState();
    await open(undefined, (u) => (u.includes('/bots/ana/files') ? filesPage(now, u.includes('media=true') ? null : now.length) : empty(u)));
    expect(await screen.findByRole('heading', { name: 'Nothing yet' })).toBeTruthy();
    const changed = () => act(() => dispatch('tasks', [{ seq: 2, id: 't7', kind: 'files', kinds: ['files'] }]));
    now = [still];
    changed();
    const section = await screen.findByRole('region', { name: 'Made recently' });
    expect(await within(section).findByRole('button', { name: 'Frame 2' })).toBeTruthy();
    resetPatchState(); // past the gap between two reads of one key
    now = [];
    changed();
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Made recently' })).toBeNull());
  });
});

const stopped: LastStop = {
  kind: 'stopped',
  tone: 'alert',
  needs_person: true,
  action: 'review',
  at: '2026-11-18T10:00:00Z',
  reason: 'The run ended with an error before it finished.',
  text: 'Last run stopped partway.',
};
const stoppedReply = (u: string) => (u.includes('/api/v2/status?bot=ana') ? { body: { bot: '0190-ana', status: { state: 'crashed', last_stop: stopped } } } : undefined);

describe('Last run @s639', () => {
  it('opens what happened from the Stopped pill, and Review opens the stopped run in Settings', async () => {
    const router = await open(undefined, stoppedReply);
    fireEvent.click(await screen.findByRole('button', { name: 'Stopped' }));
    const dialog = await screen.findByRole('dialog', { name: 'Last run' });
    expect(within(dialog).getByText('Yes: say whether to try it again or let it go.')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Review' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/settings/agents'));
    expect(router.state.location.search).toEqual({ open: 'ana' });
  });

  it('tells someone who does not manage the agent that a manager decides, with no Review', async () => {
    queryClient.setQueryData(agentsQuery.queryKey, [{ ...roster[0]!, can_manage: false }]);
    await open(undefined, stoppedReply);
    fireEvent.click(await screen.findByRole('button', { name: 'Stopped' }));
    const dialog = await screen.findByRole('dialog', { name: 'Last run' });
    expect(within(dialog).getByText('Yes: a person who manages this agent decides whether to try it again.')).toBeTruthy();
    expect(within(dialog).queryByRole('button', { name: 'Review' })).toBeNull();
  });
});

describe('Assigned to others', () => {
  const task = (id: string, title: string) => ({ id, number: null, title, status: 'open', pipeline_id: null, owner_id: 'human:p2', updated_at: '2026-11-18T10:00:00Z' });
  const page = (count: number, tasks: ReturnType<typeof task>[], next: string | null) => ({
    body: { bot: '0190-ana', tabs: [{ key: 'others', name: 'Assigned to others', count, ids: tasks.map((t) => t.id), next }], tasks },
  });

  it('reads the next page from its cursor on N more', async () => {
    await open(undefined, (u) => {
      if (!u.includes('/bots/ana/task-tabs/tasks?tab=others')) return undefined;
      return u.includes('before=') ? page(3, [task('t3', 'Order the chairs')], null) : page(3, [task('t1', 'Book the venue'), task('t2', 'Print the menus')], '2026-11-18|t2');
    });
    const section = await screen.findByRole('region', { name: 'Assigned to others' });
    fireEvent.click(await within(section).findByRole('button', { name: '1 more' }));
    expect(await within(section).findByText('Order the chairs')).toBeTruthy();
    expect(reads.some((u) => u.includes('tab=others') && u.includes('before=2026-11-18%7Ct2'))).toBe(true);
    expect(within(section).queryByRole('button', { name: /more/ })).toBeNull();
  });
});
