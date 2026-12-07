import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/api/client';
import { liveQuery, ticoRoomQuery, timelineQuery } from '@/conversation';
import { configQuery, meQuery, queryClient } from '@/data';
import { PageIntro, resetIntros, useIntroLines } from './Intro';
import { askReplay, introKey, INTROS } from './intros';
import { introsSeenQuery, ticoPowerQuery } from './queries';

const ROOM = 'room-1';
const wait = (ms = 20) => act(() => new Promise((r) => setTimeout(r, ms)));

/** Tico's sheet in the frame's place for it, with what the intros said as its messages (TicoSheet draws them among the
    real ones). */
function Chat({ shut }: { shut: boolean }) {
  const lines = useIntroLines();
  return (
    <div data-sheet="tico" data-shut={shut || undefined}>
      <aside aria-label="Tico">
        {lines.map((m) => (
          <p key={m.id} data-from={m.sender_id}>
            {m.body}
          </p>
        ))}
      </aside>
    </div>
  );
}

interface Seed {
  role?: string;
  seen?: Record<string, string>;
  owed?: boolean;
  /** The company's config not read yet. */
  noConfig?: boolean;
}

function seed({ role = 'owner', seen = {}, owed = false, noConfig = false }: Seed = {}) {
  queryClient.setQueryData(meQuery.queryKey, { id: role === 'agent' ? 'bot:ops' : 'human:maya', email: '', role, slug: null } as never);
  if (!noConfig) queryClient.setQueryData(configQuery.queryKey, { onboarding_needed: owed } as never);
  queryClient.setQueryData(ticoRoomQuery.queryKey, ROOM);
  queryClient.setQueryData(ticoPowerQuery.queryKey, { available: true, bot: 'assistant', can_turn_on: false, state: 'active' });
  queryClient.setQueryData(introsSeenQuery.queryKey, seen);
  queryClient.setQueryData(timelineQuery(ROOM).queryKey, { pages: [{ messages: [], next_cursor: null }], pageParams: [null] } as never);
}

/** The app at `path`, with `page` in its page sheet and Tico's sheet open or tucked (`shut`); on a phone, the phone's
    cards with `card` up. A fresh one each time. */
function mount(path: string, page: ReactNode = null, shut = false, card?: string) {
  cleanup();
  const root = createRootRoute({
    component: () => (
      <>
        <div className={card ? 'phone' : undefined} data-card={card}>
          {page && <main className="pane page">{page}</main>}
          <Chat shut={shut} />
        </div>
        <PageIntro />
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [path] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const chat = () => screen.getByRole('complementary', { name: 'Tico' });
const said = () => [...chat().querySelectorAll('p')].map((p) => p.textContent);
const posts = () => vi.mocked(api.post).mock.calls.filter(([path]) => path === '/api/v2/preferences/intros.seen').map(([, body]) => (body as { value: Record<string, string> }).value);
const BOX = { top: 10, left: 10, width: 120, height: 30, right: 130, bottom: 40, x: 10, y: 10, toJSON: () => ({}) } as DOMRect;

beforeEach(() => {
  queryClient.setDefaultOptions({ queries: { retry: false, staleTime: Infinity } });
  vi.spyOn(api, 'get').mockRejectedValue(new Error('not in this test'));
  // the server adds the page sent to those kept, as backend/preferences_routes.py seen_union does
  vi.spyOn(api, 'post').mockImplementation(async (_path: string, body: unknown) => ({ value: { ...(body as { value: object }).value, ...queryClient.getQueryData<Record<string, string>>(introsSeenQuery.queryKey) } }) as never);
});

afterEach(() => {
  act(() => resetIntros());
  queryClient.clear();
  delete document.documentElement.dataset.layout;
  vi.restoreAllMocks();
});

describe('page intros', () => {
  it('play once per person as Tico’s own message, which stays in the chat; sending only that page as seen', async () => {
    seed();
    const router = mount('/company/rules');
    await waitFor(() => expect(said()).toEqual([INTROS.rules!.line]));
    expect(chat().querySelector('p')?.dataset.from).toBe('bot:tico');
    expect(posts()).toEqual([{ rules: expect.any(String) }]);

    await act(() => router.navigate({ to: '/library/docs' as never }));
    await waitFor(() => expect(said()).toEqual([INTROS.rules!.line, INTROS.docs!.line]));
    expect(posts().at(-1)).toEqual({ docs: expect.any(String) });

    await act(() => router.navigate({ to: '/company/rules' as never }));
    await wait();
    expect(said()).toHaveLength(2);
  });

  it('do not play where this person has had it, nor ever for an agent', async () => {
    seed({ seen: { rules: '2026-11-20T10:00:00.000Z' } });
    mount('/company/rules');
    await wait();
    expect(said()).toEqual([]);
    act(() => resetIntros());
    queryClient.clear();

    seed({ role: 'agent' });
    mount('/company/rules');
    await wait();
    expect(said()).toEqual([]);
    expect(posts()).toEqual([]);
  });

  it('wait while Tico is answering, then play at the next quiet moment', async () => {
    seed();
    const run = { run: 'r1', bot: 'bot:assistant', parts: [], typing: null, doing: 'think' as const, ended: false };
    queryClient.setQueryData(liveQuery(ROOM).queryKey, [run]);
    mount('/company/routines');
    await wait();
    expect(said()).toEqual([]);
    expect(posts()).toEqual([]);

    act(() => {
      queryClient.setQueryData(liveQuery(ROOM).queryKey, [{ ...run, ended: true }]);
    });
    await waitFor(() => expect(said()).toEqual([INTROS.routines!.line]));
  });

  it('wait while the first run is open or setup is still owed', async () => {
    seed();
    const router = mount('/company/usage?setup=name');
    await wait();
    expect(said()).toEqual([]);
    await act(() => router.navigate({ to: '/company/usage' as never }));
    await waitFor(() => expect(said()).toEqual([INTROS.usage!.line]));
    act(() => resetIntros());
    queryClient.clear();

    seed({ owed: true });
    mount('/company/usage');
    await wait();
    expect(said()).toEqual([]);
    expect(posts()).toEqual([{ usage: expect.any(String) }]);
  });

  it('wait for an owner until the company’s config says setup is done', async () => {
    seed({ noConfig: true });
    mount('/company/usage');
    await wait();
    expect(said()).toEqual([]);
    act(() => {
      queryClient.setQueryData(configQuery.queryKey, { onboarding_needed: false } as never);
    });
    await waitFor(() => expect(said()).toEqual([INTROS.usage!.line]));
  });

  it('say it again on "Show me how this works" where the page has one', async () => {
    seed();
    const router = mount('/company/finance');
    await waitFor(() => expect(said()).toEqual([INTROS.finance!.line]));
    act(() => void askReplay());
    await waitFor(() => expect(said()).toEqual([INTROS.finance!.line, INTROS.finance!.line]));
    expect(posts()).toHaveLength(1);

    await act(() => router.navigate({ to: '/tasks/p1/7' as never }));
    await wait();
    expect(askReplay()).toBe(false);
  });

  it('count "Show me how this works" before the first visit’s as that one: said once, seen once', async () => {
    seed({ noConfig: true });
    mount('/company/finance');
    await wait();
    expect(said()).toEqual([]);
    act(() => void askReplay());
    await waitFor(() => expect(said()).toEqual([INTROS.finance!.line]));
    act(() => {
      queryClient.setQueryData(configQuery.queryKey, { onboarding_needed: false } as never);
    });
    await wait();
    expect(said()).toEqual([INTROS.finance!.line]);
    expect(posts()).toHaveLength(1);
  });

  it('say it in Tico’s chat and point at the page; with Tico folded on a computer wait, marking nothing', async () => {
    seed();
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(BOX);
    const tool = <div data-target="tool:shopify">Shopify</div>;
    mount('/library/tools', tool, true);
    await wait(50);
    expect(said()).toEqual([]);
    expect(document.querySelector('.intro-spot')).toBeNull();
    expect(posts()).toEqual([]);

    act(() => document.querySelector('[data-sheet="tico"]')!.removeAttribute('data-shut'));
    await waitFor(() => expect(said()).toEqual([INTROS.tools!.line]));
    expect(document.querySelector('.intro-spot')?.textContent).toBe('Tico holds the keys');
    expect(posts()).toEqual([{ tools: expect.any(String) }]);
  });

  it('on a phone draw nothing over the page: wait until Tico’s card is up, then say it there with no spotlight', async () => {
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(BOX);
    const tool = <div data-target="tool:shopify">Shopify</div>;
    document.documentElement.dataset.layout = 'cards';
    seed();
    mount('/library/tools', tool, false, 'none');
    await wait(50);
    expect(said()).toEqual([]);
    expect(posts()).toEqual([]);

    act(() => document.querySelector<HTMLElement>('.phone')!.setAttribute('data-card', 'chat'));
    await wait();
    expect(said()).toEqual([]);

    act(() => document.querySelector<HTMLElement>('.phone')!.setAttribute('data-card', 'tico'));
    await waitFor(() => expect(said()).toEqual([INTROS.tools!.line]));
    expect(document.querySelector('.intro-spot')).toBeNull();
    expect(posts()).toEqual([{ tools: expect.any(String) }]);
  });

  it('point only at what shows: never into a tucked sheet, and at an element that draws a moment later', async () => {
    seed();
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockReturnValue(BOX);
    const tucked = (
      <div data-shut="">
        <button type="button" data-target="skills:new">
          New skill
        </button>
      </div>
    );
    mount('/library/skills', tucked);
    await waitFor(() => expect(said()).toEqual([INTROS.skills!.line]));
    await wait(1100);
    expect(document.querySelector('.intro-spot')).toBeNull();
    act(() => resetIntros());
    queryClient.clear();

    seed();
    mount('/company/rules');
    await waitFor(() => expect(said()).toEqual([INTROS.rules!.line]));
    const late = document.createElement('a');
    late.dataset.target = 'constitution';
    await wait(300);
    act(() => void document.body.append(late));
    await waitFor(() => expect(document.querySelector('.intro-spot')?.textContent).toBe('Above every rule: agents can’t change it'));
    late.remove();
  });
});

/* Every route file has its intro, or none on purpose, each with why. A new route file fails here until it is decided. */
const ROUTES: Record<string, [path: string, intro: string | null]> = {
  // developers' pictures, not the product
  '[_]dev.dot.tsx': ['/_dev/dot', null],
  '[_]dev.kinds.tsx': ['/_dev/kinds', null],
  'alignment.tsx': ['/alignment', 'alignment'],
  'calendar.tsx': ['/calendar', 'calendar'],
  // a call is a conversation under way: never interrupted
  'call.$room.tsx': ['/call/r1', null],
  'company.finance.tsx': ['/company/finance', 'finance'],
  'company.index.tsx': ['/company', 'company'],
  // the old Growth and Listening addresses only pass on, to Strategy and Market
  'company.growth.tsx': ['/company/growth', null],
  'company.listening.tsx': ['/company/listening', null],
  'company.market.tsx': ['/company/market', 'market'],
  'company.products.tsx': ['/company/products', 'products'],
  'company.risk.tsx': ['/company/risk', 'risk'],
  'company.risk_.disputes.tsx': ['/company/risk/disputes', 'risk'],
  'company.routines.tsx': ['/company/routines', 'routines'],
  'company.rules.tsx': ['/company/rules', 'rules'],
  'company.rules_.links.tsx': ['/company/rules/links', 'rules'],
  'company.strategy.tsx': ['/company/strategy', 'strategy'],
  'company.strategy_.$tab.tsx': ['/company/strategy/goals', 'strategy'],
  'company.usage.tsx': ['/company/usage', 'usage'],
  // old Flow links and the landing address only pass on to a page that has its own
  'flow.$task.tsx': ['/flow/t1', null],
  'flow.index.tsx': ['/flow', null],
  'improve.tsx': ['/improve', 'improve'],
  'inbox.tsx': ['/inbox', 'inbox'],
  'index.tsx': ['/', null],
  'learned.tsx': ['/learned', 'learned'],
  // one doc, read or written: its words are the page
  'library.$doc.tsx': ['/library/d1', null],
  'library.contacts.tsx': ['/library/contacts', 'contacts'],
  'library.docs.tsx': ['/library/docs', 'docs'],
  'library.files.tsx': ['/library/files', 'files'],
  'library.pages.tsx': ['/library/pages', 'pages'],
  'library.index.tsx': ['/library', 'docs'],
  'library.skills.tsx': ['/library/skills', 'skills'],
  'library.tools.tsx': ['/library/tools', 'tools'],
  // operational caps, blockers, and safety net are self-explanatory in place
  'limits.tsx': ['/limits', null],
  // Needs you's old address only passes on to the Inbox
  'needs-you.tsx': ['/needs-you', null],
  'permissions.tsx': ['/permissions', 'permissions'],
  'roadmap.tsx': ['/roadmap', 'roadmap'],
  'rules.tsx': ['/rules', 'rules'],
  'rules_.links.tsx': ['/rules/links', 'rules'],
  'settings.$section.tsx': ['/settings/agents', 'settings'],
  'settings.index.tsx': ['/settings', 'settings'],
  // the design system's reference, not a product page
  'settings.style-guide.tsx': ['/settings/style-guide', null],
  'tags.$tag.tsx': ['/tags/vip', 'tags'],
  'tags.index.tsx': ['/tags', 'tags'],
  // a task is its own chat with its agents: the work, never a tour
  'task.$task.tsx': ['/task/t1', null],
  'tasks.$pipeline.$task.$tab.tsx': ['/tasks/eng/7/files', null],
  'tasks.$pipeline.$task.index.tsx': ['/tasks/eng/7', null],
  'tasks.$pipeline.edit.tsx': ['/tasks/eng/edit', 'pipeline'],
  'tasks.$pipeline.index.tsx': ['/tasks/eng', 'tasks'],
  'tasks.all.tsx': ['/tasks/all', 'tasks'],
  'tasks.index.tsx': ['/tasks', 'tasks'],
  'team.$who.tsx': ['/team/scout', 'who'],
  // the org chart: the rail's Team has it too, so it needs no tour
  'team.index.tsx': ['/team', null],
  // one thread is a conversation: never interrupted
  'threads.$thread.tsx': ['/threads/th1', null],
  'threads.catch-up.tsx': ['/threads/catch-up', 'threads'],
  'threads.index.tsx': ['/threads', 'threads'],
  'threads.mail.tsx': ['/threads/mail', 'threads'],
  'threads.messaging.tsx': ['/threads/messaging', 'threads'],
  'updates.$tab.tsx': ['/updates/daily', 'alignment'],
  'updates.index.tsx': ['/updates', 'alignment'],
};

it('maps every route file to its intro, under /next too', () => {
  const files = Object.keys(import.meta.glob('../routes/*.tsx'))
    .map((f) => f.replace('../routes/', ''))
    .filter((f) => f !== '__root.tsx')
    .sort();
  expect(files).toEqual(Object.keys(ROUTES).sort());
  for (const [file, [path, intro]] of Object.entries(ROUTES)) {
    expect([file, introKey(path)]).toEqual([file, intro]);
    expect(introKey(`/next${path === '/' ? '' : path}`)).toBe(intro);
    if (intro && intro !== 'who') expect(INTROS[intro]).toBeTruthy();
  }
});
