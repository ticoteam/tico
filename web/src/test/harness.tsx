import { QueryClientProvider, type QueryClient } from '@tanstack/react-query';
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterProvider,
  type AnyRoute,
  type AnyRouter,
  type Router,
  type RouteComponent,
  type RouterHistory,
} from '@tanstack/react-router';
import { render } from '@testing-library/react';
import type { ReactNode } from 'react';
import { vi } from 'vitest';
import { queryClient } from '@/data/query-client';

type RouterOptions = Omit<Parameters<typeof createRouter>[0], 'routeTree' | 'history'>;

/** A router over a tree only the test knows: its addresses are loose, its history the memory history it was made with. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- AnyRouter's own parameters, but with its history typed
export type TestRouter = Router<any, any, any, RouterHistory, any>;

export interface Around {
  /** The query client the page reads with; the app's shared one unless a test brings its own. */
  client?: QueryClient;
  /** Drawn beside the router inside the client, such as `<Toasts />`. */
  beside?: ReactNode;
  /** Wraps the router inside the client, such as a `QueryErrorResetBoundary`. */
  wrap?: (router: ReactNode) => ReactNode;
}

export interface Mount extends RouterOptions, Around {
  /** Handed the router before it draws: `{ bind }` lends it to the action layer as the shell does. */
  bind?: (bound: { router: TestRouter }) => void;
}

/** The `wrapper` for render and renderHook: the shared query client, as the app's root provides it. */
export function withQuery({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
}

/** A router over `routeTree` whose address starts at `at`, kept in memory. */
export function memoryRouter(routeTree: AnyRoute, at: string, options: RouterOptions = {}): TestRouter {
  return createRouter({ ...options, routeTree, history: createMemoryHistory({ initialEntries: [at] }) }) as TestRouter;
}

/** Renders a router the test made under the query client, as the app's root does, and hands it back. */
export function renderRouter<R extends AnyRouter>(router: R, { client = queryClient, beside, wrap }: Around = {}): R {
  const view = <RouterProvider router={router} />;
  render(
    <QueryClientProvider client={client}>
      {wrap ? wrap(view) : view}
      {beside}
    </QueryClientProvider>,
  );
  return router;
}

/** Renders `routeTree` at `at` under the query client. Returns the router to steer or read. */
export function renderRoute(routeTree: AnyRoute, at = '/', { client, beside, wrap, bind, ...options }: Mount = {}): TestRouter {
  const router = memoryRouter(routeTree, at, options);
  bind?.({ router });
  return renderRouter(router, { client, beside, wrap });
}

/** Renders `component` as the only route, at `at`. */
export function renderAt(component: RouteComponent, at = '/', mount: Mount = {}): TestRouter {
  return renderRoute(createRootRoute({ component }), at, mount);
}

/** Draws `node` on a page at `path` (its query string kept in the address only), beside a catch-all route that draws
    nothing, so a link the page follows lands somewhere the test can read from `router.state.location`. */
export function mountAt(path: string, node: ReactNode = null, mount: Mount = {}): TestRouter {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({ getParentRoute: () => root, path: path.split('?')[0] ?? '/', component: () => node });
  const any = createRoute({ getParentRoute: () => root, path: '$', component: () => null });
  return renderRoute(root.addChildren([page, any]), path, mount);
}

/** One fetch the page made, its JSON body read back. */
export interface Call {
  url: string;
  method: string;
  body: unknown;
}

/** A server's answer by status and JSON body. */
export interface Reply {
  status: number;
  body: unknown;
}

export const ok = (body: unknown = {}): Reply => ({ status: 200, body });

/** A JSON response. */
export const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

type Answer = Response | Reply;

/** Stubs `fetch` with `answer` and returns the calls it saw, in order. An answer is a Response, sent as it is, or a
    Reply, sent as JSON. A string body is read back as JSON; any other body (a FormData) is kept as it was sent. The
    stub goes at the end of each test with the other globals (setup.ts). */
export function mockFetch(
  answer: (url: string, method: string, body: unknown, init?: RequestInit) => Answer | Promise<Answer>,
  calls: Call[] = [],
): Call[] {
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body;
    calls.push({ url, method, body });
    const r = await answer(url, method, body, init);
    return r instanceof Response ? r : json(r.body, r.status);
  });
  return calls;
}

/** The calls that change something: every one but a read. */
export const writes = (calls: Call[]): Call[] => calls.filter((c) => c.method !== 'GET');
