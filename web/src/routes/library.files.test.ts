import { QueryClient } from '@tanstack/react-query';
import { afterEach, expect, it, vi } from 'vitest';
import { loadFiles } from '@/features/library/routing';
import { Route } from './library.files';

afterEach(() => vi.unstubAllGlobals());

const reads: string[] = [];
function serve() {
  reads.length = 0;
  vi.stubGlobal('fetch', async (url: string) => {
    reads.push(String(url));
    const body = String(url).includes('/files/search') ? { files: [] } : { files: [], next_cursor: null };
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
}

it('reloads when the tag changes, and leaves it out with a file open', () => {
  const deps = Route.options.loaderDeps!;
  expect(deps({ search: { kind: 'doc', tag: 'bug' } } as never)).toEqual({ kind: 'doc', file: undefined, q: undefined, tag: 'bug' });
  expect(deps({ search: { file: 'f1', tag: 'bug', q: 'plan' } } as never)).toEqual({ kind: undefined, file: 'f1', q: undefined, tag: undefined });
});

it('warms the tagged list and search the page reads, never the untagged ones', async () => {
  serve();
  const qc = new QueryClient();
  await loadFiles(qc, { kind: 'doc', tag: 'bug' });
  expect(qc.getQueryData(['files', 'list', 'doc', 'bug'])).toBeTruthy();
  expect(qc.getQueryData(['files', 'list', 'doc', ''])).toBeUndefined();
  expect(reads.every((u) => u.includes('tag=bug'))).toBe(true);
  // a search is warmed, not waited for: the page draws while it is read
  void loadFiles(qc, { kind: 'doc', tag: 'bug', q: 'plan' });
  await vi.waitFor(() => expect(qc.getQueryData(['files', 'search', 'plan', 'doc', 'bug'])).toBeTruthy());
  expect(qc.getQueryData(['files', 'search', 'plan', 'doc', ''])).toBeUndefined();
  qc.clear();
});
