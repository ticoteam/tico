import { QueryClient } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { loadFiles } from '@/features/library/routing';
import { Route as DocsRoute } from '@/routes/library.docs';
import { Route } from '@/routes/library.files';
import { Route as PagesRoute } from '@/routes/library.pages';

afterEach(() => vi.unstubAllGlobals());

const reads: string[] = [];
function serve() {
  reads.length = 0;
  vi.stubGlobal('fetch', async (url: string) => {
    reads.push(String(url));
    const u = String(url);
    const body = u.includes('/files/search')
      ? { results: [] }
      : u.includes('/doc-sources')
        ? { sources: [], next_cursor: null }
        : u.includes('/docs')
          ? { docs: [], next_cursor: null }
          : { files: [], next_cursor: null };
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
}

it('reloads when the tag changes, and leaves it out with a file open', () => {
  const deps = Route.options.loaderDeps!;
  expect(deps({ search: { kind: 'document', tag: 'bug' } } as never)).toEqual({ kind: 'document', file: undefined, q: undefined, tag: 'bug' });
  expect(deps({ search: { file: 'f1', tag: 'bug', q: 'plan' } } as never)).toEqual({ kind: undefined, file: 'f1', q: undefined, tag: undefined });
});

it('warms the tagged list and search the page reads, never the untagged ones', async () => {
  serve();
  const qc = new QueryClient();
  await loadFiles(qc, { kind: 'document', tag: 'bug' });
  expect(qc.getQueryData(['files', 'list', 'document', 'bug'])).toBeTruthy();
  expect(qc.getQueryData(['files', 'list', 'document', ''])).toBeUndefined();
  expect(reads.every((u) => u.includes('tag=bug'))).toBe(true);
  // a search is warmed, not waited for: the page draws while it is read
  void loadFiles(qc, { kind: 'document', tag: 'bug', q: 'plan' });
  await vi.waitFor(() => expect(qc.getQueryData(['files', 'search', 'plan', 'document', 'bug'])).toBeTruthy());
  expect(qc.getQueryData(['files', 'search', 'plan', 'document', ''])).toBeUndefined();
  qc.clear();
});

it('warms docs for kind=doc and external sources for kind=external', async () => {
  serve();
  const qc = new QueryClient();
  await loadFiles(qc, { kind: 'doc' });
  expect(qc.getQueryData(['docs', 'list'])).toBeTruthy();
  await loadFiles(qc, { kind: 'external' });
  expect(qc.getQueryData(['docs', 'sources'])).toBeTruthy();
  qc.clear();
});

it('drops the filters External cannot take, archived included, before the loader or the page reads', () => {
  const parse = Route.options.validateSearch as (raw: Record<string, unknown>) => unknown;
  expect(parse({ kind: 'external', archived: '1', tag: 'bug', writer: 'bot:ops', q: 'plan' })).toEqual({ kind: 'external', q: 'plan' });
  expect(parse({ kind: 'image', stale: '1', archived: '1' })).toEqual({ kind: 'image', archived: 1 });
});

it('redirects /library/pages and /library/docs cleanly to /library/files preserving query params', () => {
  const catchRedirect = (fn: () => unknown) => {
    try {
      fn();
      return null;
    } catch (e) {
      return e as { options?: { to?: string; replace?: boolean; search?: Record<string, unknown> } };
    }
  };
  const pagesList = catchRedirect(() => PagesRoute.options.beforeLoad!({ search: { tag: 'starred', linked: 'task:1', stale: true, q: 'plan' } } as never));
  expect(pagesList?.options).toMatchObject({ to: '/library/files', replace: true, search: { kind: 'page', tag: 'starred', linked: 'task:1', stale: 1, q: 'plan' } });

  const pageDetail = catchRedirect(() => PagesRoute.options.beforeLoad!({ search: { file: 'file-abc', v: 2, vs: 1 } } as never));
  expect(pageDetail?.options).toMatchObject({ to: '/library/files', replace: true, search: { file: 'file-abc', v: 2, vs: 1 } });

  const docsList = catchRedirect(() => DocsRoute.options.beforeLoad!({ search: { q: 'handbook', archived: 1 } } as never));
  expect(docsList?.options).toMatchObject({ to: '/library/files', replace: true, search: { kind: 'doc', q: 'handbook', archived: 1 } });

  // a thread's link keeps its chat beside the page, and a task open over it stays open
  const thread = { chat: 'agent:ops', via: 'thread', task: '12' };
  const fromThread = catchRedirect(() => PagesRoute.options.beforeLoad!({ search: { file: 'file-abc', ...thread } } as never));
  expect(fromThread?.options?.search).toEqual({ file: 'file-abc', ...thread });
  const docsFromThread = catchRedirect(() => DocsRoute.options.beforeLoad!({ search: { q: 'handbook', ...thread } } as never));
  expect(docsFromThread?.options?.search).toEqual({ kind: 'doc', q: 'handbook', ...thread });

  const sourcesList = catchRedirect(() => DocsRoute.options.beforeLoad!({ search: { tab: 'sources', panel: 'src-1' } } as never));
  expect(sourcesList?.options).toMatchObject({ to: '/library/files', replace: true, search: { kind: 'external', panel: 'src-1' } });
});
