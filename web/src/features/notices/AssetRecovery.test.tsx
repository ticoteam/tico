import { QueryClientProvider } from '@tanstack/react-query';
import {
  createBrowserHistory,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  lazyRouteComponent,
  Outlet,
  RouterProvider,
  type AnyRouter,
  type RouteComponent,
  type RouterHistory,
  useRouter,
} from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as z from 'zod/mini';
import { runIn } from '@/actions/run';
import { defineAction, type AnyAction, type Via } from '@/actions/types';
import { queryClient } from '@/data';
import type * as CallsRouting from '@/features/calls/routing';
import { callState } from '@/features/calls/routing';
import type * as SupportRouting from '@/features/support/routing';
import { loadingReporter } from '@/features/support/routing';
import { Toasts } from '@/kit/Toast';
import { onBuildChange, resetBuild, sawBuild } from '@/lib/build';
import { AssetRecovery } from './AssetRecovery';
import { Cover } from './Cover';
import type * as Queries from './queries';
import { signedIn } from './queries';
import { isAssetFailure, startRecovery } from './recovery';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('./queries', async (actual) => ({ ...(await actual<typeof Queries>()), signedIn: vi.fn() }));
vi.mock('@/features/support/routing', async (actual) => ({ ...(await actual<typeof SupportRouting>()), loadingReporter: vi.fn(() => false) }));
vi.mock('@/features/calls/routing', async (actual) => ({ ...(await actual<typeof CallsRouting>()), callState: vi.fn() }));

type Call = ReturnType<typeof callState>;

/** The page, as a browser holds it: its address (the real one, which the router's history moves), and the ways to
    leave it, which jsdom cannot do. */
function page() {
  const real = window.location;
  const go = { assign: vi.fn(), replace: vi.fn(), reload: vi.fn() };
  const stub = { ...go };
  for (const k of ['href', 'origin', 'pathname', 'search', 'hash'] as const) Object.defineProperty(stub, k, { get: () => real[k] });
  vi.stubGlobal('location', stub);
  return go;
}

/** This page's build: the entry script a built page carries. */
function entry(name: string) {
  document.head.append(Object.assign(document.createElement('script'), { type: 'module', src: name }));
}

const stops: (() => void)[] = [];
/** Recovery as main.tsx starts it, once for the page. */
const recover = (router?: AnyRouter) => void stops.push(startRecovery(router));

function Fault() {
  const router = useRouter();
  return (
    <p>
      Page fault <button onClick={() => void router.invalidate({ sync: true })}>Try again</button>
    </p>
  );
}

/** The app's pages under a menu, Tasks first, with recovery and its card beside the router in #root, as main.tsx has
    them. */
function app(history: RouterHistory, library: RouteComponent = () => <p>Library</p>) {
  const shell = () => (
    <>
      <nav>Menu</nav>
      <Outlet />
    </>
  );
  const root = createRootRoute({ component: shell, errorComponent: Fault });
  const pages = [
    createRoute({ getParentRoute: () => root, path: '/tasks', component: () => <p>Tasks</p> }),
    createRoute({ getParentRoute: () => root, path: '/library', component: library, errorComponent: Fault }),
    createRoute({ getParentRoute: () => root, path: '/call/$id', component: () => <p>Call</p> }),
  ];
  const router = createRouter({ routeTree: root.addChildren(pages), history });
  recover(router);
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <AssetRecovery />
      <Toasts />
    </QueryClientProvider>,
    { container: document.body.appendChild(Object.assign(document.createElement('div'), { id: 'root' })) },
  );
  return router;
}

/** A dynamic import as Vite's build wraps it (__vitePreload): its failure is told as `vite:preloadError`, then thrown. */
const asBuilt =
  <T,>(load: () => Promise<T>) =>
  () =>
    load().catch((err: unknown) => {
      dispatchEvent(Object.assign(new Event('vite:preloadError', { cancelable: true }), { payload: err }));
      throw err;
    });

const SHEET = '/next/assets/library-c3.css';
const sheets = () => [...document.head.querySelectorAll<HTMLLinkElement>('link[rel="stylesheet"]')];
/** Vite's own (8.4.5), word for word: a file is asked for once, and again after it failed. */
const PRELOAD_ONCE = `function preloadOnce(seen, href, preload) {
	if (href in seen) return seen[href];
	const promise = preload();
	if (!promise) {
		seen[href] = void 0;
		return;
	}
	const preloadPromise = promise.then(() => {
		seen[href] = void 0;
	}, (err) => {
		delete seen[href];
		throw err;
	});
	seen[href] = preloadPromise;
	return preloadPromise;
}`;
type PreloadOnce = (seen: Record<string, unknown>, href: string, preload: () => Promise<unknown> | undefined) => Promise<unknown> | undefined;
/** A page whose code needs a stylesheet, as Vite's build loads it: a link already in the head counts as loaded, and so
    does a file noted in `seen`; a link it saw fail does not, and a new one takes its place. */
const needsSheet = () => {
  const preloadOnce = (0, eval)(`(${PRELOAD_ONCE})`) as PreloadOnce;
  const seen = {};
  let failedLink: HTMLLinkElement | undefined;
  return lazyRouteComponent(
    asBuilt(async () => {
      await preloadOnce(seen, SHEET, () => {
        const last = failedLink;
        if (!last && sheets().some((l) => l.href.endsWith(SHEET))) return undefined;
        return new Promise((loaded, failed) => {
          const l = link('stylesheet', SHEET);
          l.addEventListener('load', loaded);
          l.addEventListener('error', () => {
            failedLink = l;
            failed(new Error(`Unable to preload CSS for ${SHEET}`));
          });
          failedLink = undefined;
          if (last?.isConnected) last.replaceWith(l);
          else document.head.append(l);
        });
      });
      return { default: () => <p>Library</p> };
    }),
  );
};
/** The browser's answer for the stylesheet in the head now, then `ms` pass. */
const answer = (type: 'load' | 'error', ms = 0) =>
  act(async () => {
    sheets()[0]?.dispatchEvent(new Event(type));
    await vi.advanceTimersByTimeAsync(ms);
  });
const pass = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms));

const fail = () => act(() => void window.dispatchEvent(new Event('vite:preloadError', { cancelable: true })));
const card = () => screen.findByRole('alertdialog', { name: "Tico couldn't finish loading" });
// This build already reloaded for its files a moment ago.
const reloadedAlready = () => sessionStorage.setItem('tico-next:assets-reloaded', JSON.stringify({ build: '', at: Date.now() }));
const ME = { id: 'human:me', email: '', role: 'person', slug: null };

beforeEach(() => {
  vi.mocked(signedIn).mockResolvedValue(true);
  vi.mocked(callState).mockReturnValue({ phase: 'idle' } as Call);
});

afterEach(() => {
  stops.splice(0).forEach((stop) => stop());
  vi.unstubAllGlobals();
  sessionStorage.clear();
  document.head.querySelectorAll('script, link').forEach((s) => s.remove());
  resetBuild();
  queryClient.clear();
});

/** An element's load error, as the browser sends it (it does not bubble; the target is the element). */
function failedLoad(el: Element): Event {
  const e = new Event('error');
  Object.defineProperty(e, 'target', { value: el });
  return e;
}

const script = (src: string) => Object.assign(document.createElement('script'), { src });
const link = (rel: string, href: string) => Object.assign(document.createElement('link'), { rel, href });
const rejected = (reason: unknown) => Object.assign(new Event('unhandledrejection'), { reason });

describe('Asset recovery @s1197', () => {
  it('keeps the app and the notice behind a recovery card out of the focus order', async () => {
    const view = (planLocked: boolean, recover: boolean) => (
      <>
        <div data-testid="app">App</div>
        {planLocked && <Cover label="Plan"><button className="btn-fill">Billing</button></Cover>}
        {recover && <AssetRecovery />}
      </>
    );
    reloadedAlready();
    recover();
    const { rerender } = render(view(true, true));
    const plan = screen.getByRole('alertdialog', { name: 'Plan' }) as HTMLElement;
    fail();
    await card();
    // the card comes after the session check: its cover takes the focus once drawn
    await waitFor(() => expect(plan.inert).toBe(true));
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Reload' }));
    rerender(view(false, true));
    expect((screen.getByTestId('app') as HTMLElement).inert).toBe(true);
    rerender(view(false, false));
    expect((screen.getByTestId('app') as HTMLElement).inert).toBe(false);
  });

  it('counts only our own files failing', () => {
    expect(isAssetFailure(new Event('vite:preloadError'))).toBe(true);
    expect(isAssetFailure(failedLoad(script('/assets/tasks-a1b2.js')))).toBe(true);
    expect(isAssetFailure(failedLoad(link('stylesheet', '/assets/tasks-a1b2.css')))).toBe(true);
    expect(isAssetFailure(failedLoad(link('modulepreload', '/assets/kit-c3d4.js')))).toBe(false); // its import says so
    expect(isAssetFailure(rejected(new TypeError('Failed to fetch dynamically imported module: /assets/x.js')))).toBe(true);
    expect(isAssetFailure(failedLoad(script('https://beacon.example.com/b.js')))).toBe(false);
    expect(isAssetFailure(failedLoad(link('icon', '/favicon.ico')))).toBe(false);
    expect(isAssetFailure(failedLoad(document.createElement('img')))).toBe(false);
    expect(isAssetFailure(rejected(new Error('The server did not answer')))).toBe(false);
  });

  it('after a release, the next page change is a full load: a link, a replace, Back; a same-page change and a call page stay', async () => {
    const go = page();
    entry('/next/assets/index-a1.js');
    window.history.replaceState(null, '', '/tasks');
    const history = createBrowserHistory();
    try {
      const router = app(history);
      await screen.findByText('Tasks');
      // The server's build is this page's: pages change in place.
      sawBuild('/next/assets/index-a1.js');
      await act(() => router.navigate({ href: '/library' }));
      await screen.findByText('Library');
      // A release.
      sawBuild('/next/assets/index-b2.js');
      await act(() => router.navigate({ href: '/library?q=plans' }));
      expect(router.state.location.search).toEqual({ q: 'plans' });
      // the desktop's "Move the call back to the app" opens the call page, then joins
      await act(() => router.navigate({ href: '/call/c1' }));
      await screen.findByText('Call');
      act(() => history.back());
      await waitFor(() => expect(go.reload).toHaveBeenCalledTimes(1));
      // (a blocked change never settles: the page is on its way out)
      act(() => void router.navigate({ href: '/tasks' }));
      await waitFor(() => expect(go.assign).toHaveBeenCalledWith('/tasks'));
      act(() => void router.navigate({ href: '/tasks', replace: true }));
      await waitFor(() => expect(go.replace).toHaveBeenCalledWith('/tasks'));
      expect(router.state.location.pathname).toBe('/library');
      expect(screen.queryByRole('alertdialog')).toBeNull();
    } finally {
      history.destroy();
      window.history.replaceState(null, '', '/');
    }
  });

  it('a page whose file is gone reloads once, by this alone: the router shows its fault rather than reload on its own', async () => {
    const go = page();
    const gone = new TypeError('Failed to fetch dynamically imported module: http://localhost:3000/next/assets/library-c3.js');
    const library = lazyRouteComponent(asBuilt(() => Promise.reject(gone)) as () => Promise<{ default: () => null }>);
    const router = app(createMemoryHistory({ initialEntries: ['/tasks'] }), library);
    await screen.findByText('Tasks');
    act(() => void router.navigate({ href: '/library' }));
    // the router reloading would leave the page suspended; it throws to the page's fault instead
    await screen.findByText('Page fault');
    await waitFor(() => expect(go.reload).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('reloads on its own at the first file that fails, and shows the card when it fails again after that reload', async () => {
    const go = page();
    const stop = startRecovery();
    const first = render(<AssetRecovery />);
    expect(screen.queryByRole('alertdialog')).toBeNull();
    fail();
    await waitFor(() => expect(go.reload).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    first.unmount();
    stop();
    // The page loaded again, the same build, and its files still fail.
    recover();
    render(
      <>
        <div data-testid="app">App</div>
        <AssetRecovery />
      </>,
    );
    fail();
    const shown = await card();
    await waitFor(() => expect((screen.getByTestId('app') as HTMLElement).inert).toBe(true));
    expect(go.reload).toHaveBeenCalledTimes(1);
    expect(within(shown).getByRole('link', { name: 'Contact Tico support' })).toBeTruthy();
    // no shell, no actions: Reload still reloads
    fireEvent.click(within(shown).getByRole('button', { name: 'Reload' }));
    expect(go.reload).toHaveBeenCalledTimes(2);
  });

  it("lets the error reporter's own file fail: no reload, no card, the app as it is", async () => {
    const go = page();
    recover();
    render(<AssetRecovery />);
    vi.mocked(loadingReporter).mockReturnValueOnce(true);
    fail();
    await act(async () => {});
    expect(signedIn).not.toHaveBeenCalled();
    expect(go.reload).not.toHaveBeenCalled();
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('shows the card, not a reload, when the tab cannot note that it reloaded', async () => {
    const go = page();
    const refuse = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('The site data is blocked', 'SecurityError');
    });
    try {
      recover();
      render(<AssetRecovery />);
      fail();
      await card();
      expect(go.reload).not.toHaveBeenCalled();
    } finally {
      refuse.mockRestore();
    }
  });

  it('keeps a call: no full load and no reload while one is joining or on, and the app stays usable', async () => {
    const go = page();
    vi.mocked(callState).mockReturnValue({ phase: 'joining' } as Call);
    entry('/next/assets/index-a1.js');
    const router = app(createMemoryHistory({ initialEntries: ['/tasks'] }));
    await screen.findByText('Tasks');
    sawBuild('/next/assets/index-b2.js');
    await act(() => router.navigate({ href: '/library' }));
    await screen.findByText('Library');
    vi.mocked(callState).mockReturnValue({ phase: 'live' } as Call);
    fail();
    await waitFor(() => expect(signedIn).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(screen.getByText('Library')).toBeTruthy();
    expect(go.assign).not.toHaveBeenCalled();
    expect(go.reload).not.toHaveBeenCalled();
  });

  it('keeps the card, not a reload, while a picked file is not sent, as it was when the file failed', async () => {
    const go = page();
    let answer = (_: boolean) => {};
    vi.mocked(signedIn).mockReturnValue(new Promise((done) => (answer = done)));
    recover();
    const view = (file: boolean) => (
      <>
        {file && <button type="button" data-unsent="">plan.pdf</button>}
        <AssetRecovery />
      </>
    );
    const { rerender } = render(view(true));
    fail();
    // the composer goes with its page before the server answers
    rerender(view(false));
    answer(true);
    await card();
    expect(go.reload).not.toHaveBeenCalled();
  });

  it('keeps the card, not a reload, for a file picked while the server was being asked', async () => {
    const go = page();
    let answer = (_: boolean) => {};
    vi.mocked(signedIn).mockReturnValue(new Promise((done) => (answer = done)));
    recover();
    const view = (file: boolean) => (
      <>
        {file && <button type="button" data-unsent="">plan.pdf</button>}
        <AssetRecovery />
      </>
    );
    const { rerender } = render(view(false));
    fail();
    rerender(view(true));
    answer(true);
    await card();
    expect(go.reload).not.toHaveBeenCalled();
  });

  it('reloads a session that ended, so the server sends it to sign-in, and never shows the card', async () => {
    const real = await vi.importActual<typeof Queries>('./queries');
    vi.mocked(signedIn).mockImplementation(real.signedIn);
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 401 })));
    const go = page();
    reloadedAlready();
    recover();
    render(<AssetRecovery />);
    fail();
    await waitFor(() => expect(go.reload).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('shows the card and leaves the app as it is when the server does not answer', async () => {
    const real = await vi.importActual<typeof Queries>('./queries');
    vi.mocked(signedIn).mockImplementation(real.signedIn);
    vi.stubGlobal('fetch', vi.fn(async () => Promise.reject(new TypeError('Failed to fetch'))));
    const go = page();
    queryClient.setQueryData(['me'], ME);
    recover();
    render(
      <>
        <div data-testid="app">App</div>
        <AssetRecovery />
      </>,
    );
    fail();
    await card();
    expect(queryClient.getQueryState(['me'])?.status).toBe('success');
    expect(queryClient.getQueryData(['me'])).toEqual(ME);
    expect(screen.getByTestId('app')).toBeTruthy();
    expect(go.reload).not.toHaveBeenCalled();
  });
});

describe('A page whose stylesheet fails', () => {
  beforeEach(() => void vi.useFakeTimers());
  afterEach(() => void vi.useRealTimers());

  const open = async () => {
    const go = page();
    entry('/next/assets/index-a1.js');
    sawBuild('/next/assets/index-a1.js');
    const router = app(createMemoryHistory({ initialEntries: ['/tasks'] }), needsSheet());
    await pass();
    act(() => void router.navigate({ href: '/library' }));
    await pass();
    expect(sheets()).toHaveLength(1);
    return { go, router };
  };
  const failForGood = async () => {
    for (const ms of [500, 1_500, 4_000, 0]) await answer('error', ms);
  };

  it('asks for the file again after a short wait, and draws the page once it loads', async () => {
    const { go } = await open();
    const first = sheets()[0];
    await answer('error', 499);
    expect(sheets()).toEqual([first]);
    await pass(1);
    expect(sheets()).toHaveLength(1);
    expect(sheets()[0]).not.toBe(first);
    await answer('error', 1_500);
    await answer('load');
    expect(screen.getByText('Library')).toBeTruthy();
    expect(sheets()).toHaveLength(1);
    expect(signedIn).not.toHaveBeenCalled();
    expect(go.reload).not.toHaveBeenCalled();
  });

  it('says so in that page alone once it has failed four times, and Try again asks for it afresh', async () => {
    const { go } = await open();
    for (const ms of [500, 1_500, 4_000]) await answer('error', ms);
    expect(screen.queryByText(/Page fault/)).toBeNull();
    await answer('error');
    expect(screen.getByText(/Page fault/)).toBeTruthy();
    expect(screen.getByText('Menu').closest('[inert]')).toBeNull();
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(go.reload).not.toHaveBeenCalled();
    // no dead link stays in the head: Try again adds the only one
    expect(sheets()).toHaveLength(0);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await pass();
    expect(screen.queryByText('Library')).toBeNull();
    // it fails again: the same fault, still no reload
    await failForGood();
    expect(screen.getByText(/Page fault/)).toBeTruthy();
    expect(screen.queryByText('Library')).toBeNull();
    expect(go.reload).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await pass();
    expect(sheets()).toHaveLength(1);
    await answer('load');
    expect(screen.getByText('Library')).toBeTruthy();
  });

  it('asks for it afresh when the page is left and opened again', async () => {
    const { router } = await open();
    await failForGood();
    await act(async () => void router.navigate({ href: '/tasks' }));
    await pass();
    expect(screen.getByText('Tasks')).toBeTruthy();
    act(() => void router.navigate({ href: '/library' }));
    await pass();
    expect(screen.queryByText('Library')).toBeNull();
    expect(sheets()).toHaveLength(1);
    await answer('load');
    expect(screen.getByText('Library')).toBeTruthy();
  });

  it('does not ask again after a release, whose files are new: the page reloads at once', async () => {
    const { go } = await open();
    sawBuild('/next/assets/index-b2.js');
    await answer('error');
    expect(go.reload).toHaveBeenCalledTimes(1);
  });

  it("says a press failed when its action's code did not load, on a call or once reloaded, whatever its caller does", async () => {
    const go = page();
    vi.mocked(callState).mockReturnValue({ phase: 'live' } as Call);
    const router = app(createMemoryHistory({ initialEntries: ['/tasks'] }));
    await pass();
    const lost = asBuilt(() => Promise.reject(new TypeError('Failed to fetch dynamically imported module: /assets/x.js')));
    const open = defineAction({ id: 'files.preview', title: 'Open', kind: 'view', input: z.strictObject({}), run: lost }) as AnyAction;
    const press = (via: Via) => act(async () => void runIn(new Map([[open.id, open]]), open.id, {}, via, router));
    await press('tico');
    await pass(100);
    expect(screen.queryByText('Could not load this view. Reload or try again.')).toBeNull();
    await press('click');
    await pass(100);
    expect(screen.getByText('Could not load this view. Reload or try again.')).toBeTruthy();
    expect(go.reload).not.toHaveBeenCalled();
  });

  it('says a press failed when no part of the page waits on its code', async () => {
    const go = page();
    reloadedAlready();
    app(createMemoryHistory({ initialEntries: ['/tasks'] }));
    await pass();
    act(() => void window.dispatchEvent(rejected(new TypeError('Failed to fetch dynamically imported module: /assets/x.js'))));
    await pass(100);
    expect(screen.getByText('Could not load this view. Reload or try again.')).toBeTruthy();
    expect(screen.getByText('Tasks')).toBeTruthy();
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(go.reload).not.toHaveBeenCalled();
  });
});

describe('Idle tab build convergence', () => {
  function setVisibility(state: DocumentVisibilityState) {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: state });
    document.dispatchEvent(new Event('visibilitychange'));
  }

  function makeRouter() {
    const root = createRootRoute({ component: () => <Outlet /> });
    const pages = [
      createRoute({ getParentRoute: () => root, path: '/tasks', component: () => <p>Tasks</p> }),
      createRoute({ getParentRoute: () => root, path: '/library', component: () => <p>Library</p> }),
    ];
    return createRouter({ routeTree: root.addChildren(pages), history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
  }

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
    setVisibility('visible');
  });

  afterEach(() => {
    vi.useRealTimers();
    delete (document as unknown as Record<string, unknown>).visibilityState;
  });

  it('does not reload on return when hidden for less than 60s even if behind', () => {
    const go = page();
    entry('/next/assets/index-a1.js');
    sawBuild('/next/assets/index-b2.js');
    recover(makeRouter());

    setVisibility('hidden');
    vi.advanceTimersByTime(59_999);
    setVisibility('visible');

    expect(go.reload).not.toHaveBeenCalled();
  });

  it('reloads once on return after 60s hidden when already behind', () => {
    const go = page();
    entry('/next/assets/index-a1.js');
    sawBuild('/next/assets/index-b2.js');
    recover(makeRouter());

    setVisibility('hidden');
    vi.advanceTimersByTime(60_000);
    setVisibility('visible');
    expect(go.reload).toHaveBeenCalledTimes(1);

    // Returning again within AGAIN_MS does not reload a second time (reloadOnce guard).
    setVisibility('hidden');
    vi.advanceTimersByTime(60_000);
    setVisibility('visible');
    expect(go.reload).toHaveBeenCalledTimes(1);
  });

  it('reloads once when sawBuild reports a new build 3s after returning visible from >= 60s hidden', () => {
    const go = page();
    entry('/next/assets/index-a1.js');
    sawBuild('/next/assets/index-a1.js');
    recover(makeRouter());

    setVisibility('hidden');
    vi.advanceTimersByTime(180_000);
    setVisibility('visible');
    expect(go.reload).not.toHaveBeenCalled();

    vi.advanceTimersByTime(3_000);
    sawBuild('/next/assets/index-b2.js');
    expect(go.reload).toHaveBeenCalledTimes(1);
  });

  it('does not reload when sawBuild changes after the 15s window or repeats the same build', () => {
    const go = page();
    entry('/next/assets/index-a1.js');
    sawBuild('/next/assets/index-a1.js');
    const seen = vi.fn();
    const unsub = onBuildChange(seen);
    recover(makeRouter());

    // Duplicate same build never notifies onBuildChange.
    sawBuild('/next/assets/index-a1.js');
    expect(seen).not.toHaveBeenCalled();

    // Return after 60s, wait > 15s, then receive a new build: outside the convergence window.
    setVisibility('hidden');
    vi.advanceTimersByTime(60_000);
    setVisibility('visible');
    vi.advanceTimersByTime(15_001);
    sawBuild('/next/assets/index-b2.js');
    expect(seen).toHaveBeenCalledTimes(1);
    expect(go.reload).not.toHaveBeenCalled();

    // Repeating the already-seen new build does not notify onBuildChange or reload when blocked earlier.
    sawBuild('/next/assets/index-b2.js');
    expect(seen).toHaveBeenCalledTimes(1);
    expect(go.reload).not.toHaveBeenCalled();
    unsub();
  });

  it('blocks idle reload for each idle guard while explicit navigation and asset-load recovery still use stay()', async () => {
    const cases: { name: string; setup: () => () => void }[] = [
      {
        name: 'role=dialog',
        setup: () => {
          const el = document.createElement('div');
          el.setAttribute('role', 'dialog');
          document.body.append(el);
          return () => el.remove();
        },
      },
      {
        name: 'role=alertdialog',
        setup: () => {
          const el = document.createElement('div');
          el.setAttribute('role', 'alertdialog');
          document.body.append(el);
          return () => el.remove();
        },
      },
      {
        name: 'dialog[open]',
        setup: () => {
          const el = document.createElement('dialog');
          el.setAttribute('open', '');
          document.body.append(el);
          return () => el.remove();
        },
      },
      {
        name: 'focused input',
        setup: () => {
          const el = document.createElement('input');
          document.body.append(el);
          el.focus();
          return () => el.remove();
        },
      },
      {
        name: 'focused textarea',
        setup: () => {
          const el = document.createElement('textarea');
          document.body.append(el);
          el.focus();
          return () => el.remove();
        },
      },
      {
        name: 'focused select',
        setup: () => {
          const el = document.createElement('select');
          document.body.append(el);
          el.focus();
          return () => el.remove();
        },
      },
      {
        name: 'focused contenteditable',
        setup: () => {
          const el = document.createElement('div');
          el.setAttribute('contenteditable', 'true');
          el.tabIndex = 0;
          document.body.append(el);
          el.focus();
          return () => el.remove();
        },
      },
      {
        name: 'data-unsent',
        setup: () => {
          const el = document.createElement('button');
          el.setAttribute('data-unsent', '');
          document.body.append(el);
          return () => el.remove();
        },
      },
      {
        name: 'active call',
        setup: () => {
          vi.mocked(callState).mockReturnValue({ phase: 'live' } as Call);
          return () => vi.mocked(callState).mockReturnValue({ phase: 'idle' } as Call);
        },
      },
    ];

    const go = page();
    entry('/next/assets/index-a1.js');
    sawBuild('/next/assets/index-b2.js');
    const router = makeRouter();
    recover(router);

    for (const c of cases) {
      const cleanup = c.setup();
      try {
        setVisibility('hidden');
        vi.advanceTimersByTime(60_000);
        setVisibility('visible');
        expect(go.reload, c.name).not.toHaveBeenCalled();
      } finally {
        cleanup();
      }
    }

    // Explicit post-release navigation and asset-load recovery still use untouched stay():
    // a dialog or focused input does NOT block them.
    const dialog = document.createElement('div');
    dialog.setAttribute('role', 'dialog');
    const input = document.createElement('input');
    dialog.append(input);
    document.body.append(dialog);
    input.focus();
    try {
      await router.load();
      void router.navigate({ href: '/library' });
      await vi.advanceTimersByTimeAsync(0);
      expect(go.assign).toHaveBeenCalledWith('/library');

      // Reset leavingUntil by advancing past the 5s leave window, then trigger an asset load failure.
      vi.advanceTimersByTime(5_001);
      fail();
      await vi.advanceTimersByTimeAsync(0);
      expect(go.reload).toHaveBeenCalledTimes(1);
    } finally {
      dialog.remove();
    }
  });
});
