import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { run } from '@/actions';
// eslint-disable-next-line no-restricted-imports -- the test lends its router to dispatch, as the shell's ActionsRoot does
import { bind } from '@/actions/bind';
import { ApiError } from '@/api/client';
import { queryClient } from '@/data';
import { ranged } from '@/test/ranged';
import { FilePreview, FileViewerHost, Preview } from './FileViewer';
import { FilesPage } from './FilesPage';
import { docQuery, fileQuery, filesQuery, fileVersionsQuery, heldFileQuery } from './queries';
import { viewing } from './viewing';

/* Files: the list, one file and its versions, and a file opened from a task or a chat. What a person sees and presses,
   and what is sent. Made-up files only. */

// jsdom lays nothing out, so the virtual list would draw no rows: here it draws them all (its own tests cover the rest),
// and so its last row is always in view: it asks for the next page as the real one does then.
vi.mock('@/kit/VirtualList', async () => {
  const { useEffect } = await import('react');
  return {
    VirtualList: <T,>({ items, getKey, renderItem, label, onReachEnd }: { items: readonly T[]; getKey: (t: T) => string; renderItem: (t: T, i: number) => ReactNode; label?: string; onReachEnd?: () => void }) => {
      useEffect(() => {
        if (items.length) onReachEnd?.();
      }, [items.length, onReachEnd]);
      return (
        <div role="list" aria-label={label}>
          {items.map((t, i) => (
            <div key={getKey(t)}>{renderItem(t, i)}</div>
          ))}
        </div>
      );
    },
  };
});
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  queryClient.clear();
  viewing.set(null);
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

interface Sent {
  url: string;
  method: string;
  body: unknown;
}
function serve(reply: (url: string, method: string) => unknown = () => ({})) {
  const sent: Sent[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    sent.push({ url: String(url), method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = reply(String(url), method);
    if (r instanceof Response) return r;
    return new Response(JSON.stringify(r), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  return sent;
}

/** A file's bytes as the server sends a range of them, here the whole file. */
function holdResponse() {
  let send: (response: Response) => void = () => {};
  const response = new Promise<Response>((resolve) => {
    send = resolve;
  });
  return { response, send };
}

function at(path: string, node: ReactNode = null) {
  const root = createRootRoute({ component: Outlet });
  const page = createRoute({ getParentRoute: () => root, path: path.split('?')[0] ?? '/', component: () => node });
  const any = createRoute({ getParentRoute: () => root, path: '$', component: () => null });
  const router = createRouter({ routeTree: root.addChildren([page, any]), history: createMemoryHistory({ initialEntries: [path] }) });
  bind({ router });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}
const linkOf = (name: string) => screen.getByRole('link', { name }).getAttribute('href');

const file = (o: Record<string, unknown> = {}) => ({
  id: 'f1',
  title: 'Sample notes',
  name: 'notes.txt',
  version: 2,
  kind: 'file',
  library_kind: 'document',
  mime: 'text/plain',
  bot: 'helper',
  last_activity_at: '2026-11-01T00:00:00Z',
  locator: 'blob',
  open: null,
  ...o,
});
const version = (n: number, current = false) => ({ version: n, current, name: 'notes.txt', size: 12, mime: 'text/plain', actor: null, created_at: '2026-11-01T00:00:00Z', url: '' });

describe('a file', () => {
  it('shows its text, Download and its versions, each a link @s52', async () => {
    serve(() => ranged('plain words'));
    queryClient.setQueryData(fileQuery('f1').queryKey, file() as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [version(2, true), version(1)]);
    at('/library/files?file=f1', <FilesPage search={{ file: 'f1' }} />);
    expect(await screen.findByText('plain words')).toBeTruthy();
    expect(linkOf('Download')).toBe('/api/v2/files/f1/versions/2');
    expect(screen.getByRole('link', { name: /v1/ }).getAttribute('href')).toBe('/library/files?file=f1&v=1');
  });

  it('opens a linked file where it lives, with no Download @s52', async () => {
    const url = 'https://docs.google.com/document/d/abcdefghijk123/edit';
    serve();
    queryClient.setQueryData(fileQuery('f1').queryKey, file({ locator: 'remote_link', open: { type: 'external', url } }) as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, []);
    at('/library/files?file=f1', <FilesPage search={{ file: 'f1' }} />);
    expect((await screen.findByRole('link', { name: 'Open in Google' })).getAttribute('href')).toBe(url);
    expect(screen.queryByRole('link', { name: 'Download' })).toBeNull();
    expect(document.querySelector('iframe')?.getAttribute('src')).toBe('https://docs.google.com/document/d/abcdefghijk123/preview');
  });

  it('draws the version asked for, as a task shows it @s76', async () => {
    const sent = serve((url) => (url.endsWith('/versions/1') ? ranged('first words') : ranged('later words')));
    queryClient.setQueryData(fileQuery('f1').queryKey, file() as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [version(2, true), version(1)]);
    at('/tasks/7', <FilePreview file="f1" version={1} />);
    expect(await screen.findByText('first words')).toBeTruthy();
    expect(sent.map((x) => x.url)).toEqual(['/api/v2/files/f1/versions/1']);
  });

  it('an older version whose versions read failed says why', async () => {
    serve((url) =>
      url === '/api/v2/files/f1/versions' ? new Response(JSON.stringify({ error: { code: 'forbidden', detail: 'No.' } }), { status: 403, headers: { 'Content-Type': 'application/json' } }) : {},
    );
    queryClient.setQueryData(fileQuery('f1').queryKey, file() as never);
    at('/tasks/7', <FilePreview file="f1" version={1} />);
    expect(await screen.findByRole('heading', { name: "This file didn't load · no access" })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('uses the historical version’s file type instead of the latest one', async () => {
    serve(() => ranged('first words'));
    queryClient.setQueryData(fileQuery('f1').queryKey, file({ mime: 'image/png', library_kind: 'image', name: 'notes.png' }) as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [
      { ...version(2, true), mime: 'image/png', name: 'notes.png' },
      version(1),
    ]);
    at('/library/files?file=f1&v=1', <FilesPage search={{ file: 'f1', v: 1 }} />);
    expect(await screen.findByText('first words')).toBeTruthy();
    expect(screen.queryByRole('img', { name: 'Sample notes' })).toBeNull();
  });

  it('keeps quoted CSV data in its original cells', async () => {
    const csv = '\uFEFFName,Notes\r\n"Acme, Inc.","First line\r\nSecond ""quoted"" line"';
    serve(() => ranged(csv));
    queryClient.setQueryData(fileQuery('f1').queryKey, file({ mime: 'text/csv', name: 'notes.csv' }) as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [{ ...version(2, true), mime: 'text/csv', name: 'notes.csv' }]);
    at('/library/files?file=f1', <FilesPage search={{ file: 'f1' }} />);
    const table = await screen.findByRole('table');
    expect(within(table).getAllByRole('row')).toHaveLength(2);
    expect(within(table).getAllByRole('cell').map((cell) => cell.textContent)).toEqual(['Acme, Inc.', 'First line\r\nSecond "quoted" line']);
  });

  it('says where a long sheet stops, and gives the whole of it', async () => {
    serve(() => ranged(`N\n${Array.from({ length: 2_100 }, (_, i) => i).join('\n')}`));
    queryClient.setQueryData(fileQuery('f1').queryKey, file({ mime: 'text/csv', name: 'long.csv' }) as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [{ ...version(2, true), mime: 'text/csv', name: 'long.csv' }]);
    at('/library/files?file=f1', <FilesPage search={{ file: 'f1' }} />);
    const cut = await screen.findByText(/First 2,000 rows/);
    expect(within(cut).getByRole('link', { name: 'Download' }).getAttribute('href')).toBe('/api/v2/files/f1/versions/2');
    expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(2_001);
  });

  it('keeps the desktop Files filters when opening an older version', async () => {
    serve(() => ranged('plain words'));
    queryClient.setQueryData(fileQuery('f1').queryKey, file() as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [version(2, true), version(1)]);
    at('/library/files?file=f1&kind=document&q=notes', <FilesPage search={{ file: 'f1', kind: 'document', q: 'notes' }} />);
    const link = await screen.findByRole('link', { name: /v1/ });
    expect(link.getAttribute('href')).toBe('/library/files?kind=document&q=notes&file=f1&v=1');
  });

  it('waits for the selected file version before previewing or offering a download', async () => {
    const ready = holdResponse();
    const requests: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      requests.push(url);
      if (url.endsWith('/versions')) return ready.response;
      return ranged(url.endsWith('/versions/1') ? 'first words' : 'later words');
    });
    queryClient.setQueryData(fileQuery('f1').queryKey, file() as never);
    at('/library/files?file=f1&v=1', <FilesPage search={{ file: 'f1', v: 1 }} />);
    await screen.findByRole('status', { name: 'Loading' });
    expect(screen.queryByRole('link', { name: 'Download' })).toBeNull();
    expect(requests).not.toContain('/api/v2/files/f1/versions/2');

    ready.send(Response.json({ versions: [version(2, true), version(1)] }));
    expect(await screen.findByText('first words')).toBeTruthy();
    expect(linkOf('Download')).toBe('/api/v2/files/f1/versions/1');
    expect(requests).not.toContain('/api/v2/files/f1/versions/2');
  });

  it('offers download and lets a phone open an older file version without clearing the filters', async () => {
    document.documentElement.dataset.layout = 'cards';
    try {
      serve(() => ranged('plain words'));
      queryClient.setQueryData(fileQuery('f1').queryKey, file() as never);
      queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [version(2, true), version(1)]);
      const router = at('/library/files?file=f1&kind=document', <FilesPage search={{ file: 'f1', kind: 'document' }} />);
      expect((await screen.findByRole('link', { name: 'Download' })).hasAttribute('data-phone')).toBe(true);
      fireEvent.click(screen.getByRole('button', { name: 'Versions' }));
      fireEvent.click(await screen.findByRole('menuitem', { name: /^v1/ }));
      await waitFor(() => expect(router.state.location.search).toMatchObject({ file: 'f1', kind: 'document', v: 1 }));
    } finally {
      delete document.documentElement.dataset.layout;
    }
  });
});

describe('tags, metadata and made from', () => {
  it('shows them on a file, and its writer ticks a tag from ⋯, sent and shown as the server answers', async () => {
    const sent = serve((_url, method) =>
      method === 'POST' ? { file: 'f1', tags: [{ id: 't1', key: 'client:acme', label: 'Acme' }, { id: 't2', key: 'launch', label: 'launch' }] } : 'plain words',
    );
    queryClient.setQueryData(['tags'], [{ id: 't1', key: 'client:acme' }, { id: 't2', key: 'launch' }]);
    const shown = { tags: [{ id: 't1', key: 'client:acme', label: 'Acme' }], metadata: { angle: 'price', ads: { meta: '238' } }, parent: { id: 'f0', title: 'Source page' }, may_edit: true };
    queryClient.setQueryData(fileQuery('f1').queryKey, file(shown) as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [version(2, true)]);
    at('/library/files?file=f1', <FilesPage search={{ file: 'f1' }} />);
    expect((await screen.findByRole('link', { name: 'Source page' })).getAttribute('href')).toBe('/library/files?file=f0');
    expect(linkOf('client:acme')).toBe('/library/files?tag=client%3Aacme');
    expect(screen.getByText('price')).toBeTruthy();
    expect(screen.getByText('{"meta":"238"}')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Tags' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'launch' }));
    await waitFor(() => expect(sent).toContainEqual(expect.objectContaining({ url: '/api/v2/files/f1/tags', method: 'POST', body: { add: ['launch'] } })));
    expect(await screen.findByRole('link', { name: 'launch' })).toBeTruthy();
  });

  it('offers no ⋯ to a reader who may not write the file', async () => {
    serve(() => ranged('plain words'));
    queryClient.setQueryData(['tags'], [{ id: 't1', key: 'client:acme' }]);
    queryClient.setQueryData(fileQuery('f1').queryKey, file({ tags: [], metadata: {}, parent: null, may_edit: false }) as never);
    queryClient.setQueryData(fileVersionsQuery('f1').queryKey, [version(2, true)]);
    at('/library/files?file=f1', <FilesPage search={{ file: 'f1' }} />);
    expect(await screen.findByText('plain words')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'More' })).toBeNull();
  });

  it('lists the files carrying a tag, with a chip that clears it', async () => {
    const sent = serve(() => ({ files: [file({ title: 'Tagged ad' })], has_more: false, next_cursor: null }));
    const router = at('/library/files?tag=client%3Aacme', <FilesPage search={{ tag: 'client:acme' }} />);
    expect(await screen.findByText('Tagged ad')).toBeTruthy();
    expect(sent.filter((s) => s.url.startsWith('/api/v2/files')).map((s) => s.url)).toEqual(['/api/v2/files?limit=100&tag=client%3Aacme']);
    fireEvent.click(screen.getByRole('button', { name: 'Clear client:acme' }));
    await waitFor(() => expect(router.state.location.search).not.toHaveProperty('tag'));
  });
});

describe('Files', () => {
  it('does not say it is empty while its docs are still being read', async () => {
    const docs = holdResponse();
    vi.stubGlobal('fetch', async (url: string) => (String(url).includes('/docs') ? docs.response : Response.json({ files: [], sources: [], next_cursor: null })));
    at('/library/files', <FilesPage search={{}} />);
    await waitFor(() => expect(queryClient.getQueryCache().getAll().some((q) => q.queryKey.includes('files') && q.state.status === 'success')).toBe(true));
    expect(screen.queryByText('No files yet')).toBeNull();
    docs.send(Response.json({ docs: [], next_cursor: null }));
    expect(await screen.findByText('No files yet')).toBeTruthy();
  });

  it('searches a filtered list without fetching its unfiltered rows and lets a failed search retry', async () => {
    let searches = 0;
    const sent = serve((url) => {
      if (url === '/api/v2/files/search?q=notes&limit=50&kind=document') {
        if (++searches === 1) return new Response(null, { status: 409 });
        return { results: [{ id: 'f1', title: 'Sample notes' }] };
      }
      return {};
    });
    at('/library/files?kind=document&q=notes', <FilesPage search={{ kind: 'document', q: 'notes' }} />);
    expect(await screen.findByRole('heading', { name: "The search didn't load · request refused" })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('link', { name: 'Sample notes' })).toBeTruthy();
    expect(searches).toBe(2);
    expect(sent.some(({ url }) => url.startsWith('/api/v2/files?'))).toBe(false);
  });

  it('lists files newest first by day, each opening in the page, and filters by kind in the address @s779', async () => {
    serve();
    const today = new Date().toISOString();
    queryClient.setQueryData(filesQuery('').queryKey, {
      pages: [
        {
          files: [
            { ...file({ id: 'f1', title: 'Fresh plan' }), last_activity_at: today },
            { ...file({ id: 'f2', title: 'Old price list' }), last_activity_at: '2026-01-02T00:00:00Z' },
          ],
          has_more: false,
          next_cursor: null,
        },
      ],
      pageParams: [''],
    } as never);
    const router = at('/library/files', <FilesPage search={{}} />);
    expect(await screen.findByText('Today')).toBeTruthy();
    expect(screen.getByText('Earlier')).toBeTruthy();
    expect(screen.getByText('Fresh plan').closest('a')?.getAttribute('href')).toBe('/library/files?file=f1');
    fireEvent.click(screen.getByRole('button', { name: 'Filter' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Images' }));
    await waitFor(() => expect(router.state.location.search).toMatchObject({ kind: 'image' }));
  });

  it("keeps last evening's file out of Today, though it is under a day old", async () => {
    serve();
    vi.useFakeTimers({ toFake: ['Date'], now: new Date(2026, 10, 18, 9) });
    try {
      queryClient.setQueryData(filesQuery('').queryKey, {
        pages: [{ files: [{ ...file({ id: 'f1', title: 'Evening notes' }), last_activity_at: new Date(2026, 10, 17, 20).toISOString() }], has_more: false, next_cursor: null }],
        pageParams: [''],
      } as never);
      at('/library/files', <FilesPage search={{}} />);
      expect(await screen.findByText('This week')).toBeTruthy();
      expect(screen.queryByText('Today')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('takes files dropped on the page sheet itself, with no wrapper around the sheet', async () => {
    serve();
    queryClient.setQueryData(filesQuery('').queryKey, { pages: [{ files: [file()], has_more: false, next_cursor: null }], pageParams: [''] } as never);
    at('/library/files', <FilesPage search={{}} />);
    const page = await screen.findByRole('main', { name: 'Files' });
    expect(page.parentElement?.classList.contains('lib-drop')).toBe(false);
    fireEvent.drop(page, { dataTransfer: { files: [new File(['x'], 'a.txt')], types: ['Files'] } });
    expect(await screen.findByRole('dialog', { name: 'Add a.txt' })).toBeTruthy();
  });

  it('shows the words a file was found by, under its name', async () => {
    serve(() => ({ results: [{ id: 'f1', title: 'agreement.docx', excerpt: 'Signed with Harbour Logistics.' }] }));
    at('/library/files?q=harbour', <FilesPage search={{ q: 'harbour' }} />);
    const row = await screen.findByRole('link', { name: /agreement\.docx/ });
    expect(within(row).getByText('Signed with Harbour Logistics.')).toBeTruthy();
  });

  it('searches within the selected file kind', async () => {
    const sent = serve(() => ({ results: [{ id: 'f1', title: 'Seed photo' }] }));
    queryClient.setQueryData(filesQuery('image').queryKey, {
      pages: [{ files: [], has_more: false, next_cursor: null }],
      pageParams: [''],
    });
    at('/library/files?kind=image&q=seed', <FilesPage search={{ kind: 'image', q: 'seed' }} />);
    expect(await screen.findByText('Seed photo')).toBeTruthy();
    expect(sent).toContainEqual(expect.objectContaining({ url: '/api/v2/files/search?q=seed&limit=50&kind=image' }));
  });
});

describe('a file from a task or a chat', () => {
  it('opens full screen over the page, whatever it is, and never goes to Files @s75 @s76', async () => {
    serve((url) => (url.includes('/versions') ? { versions: [] } : url.startsWith('/api/v2/files/p1') ? new Response('<h1>Spend by week</h1>', { headers: { 'Content-Type': 'text/html' } }) : {}));
    const plan = file({ id: 'p1', title: 'Rental Paid Social Plan', name: 'plan.html', mime: 'text/html', library_kind: 'page' });
    queryClient.setQueryData(fileQuery('p1').queryKey, plan as never);
    const router = at('/tasks?task=12', <FileViewerHost />);
    await act(async () => {
      expect((await run('files.view', { file: 'p1' }, { via: 'click' })).ok).toBe(true);
    });
    const dialog = await screen.findByRole('dialog', { name: 'Rental Paid Social Plan' });
    expect(within(dialog).getByText('Page')).toBeTruthy();
    await waitFor(() => expect(dialog.querySelector('iframe.fv-frame')).toBeTruthy());
    expect([router.state.location.pathname, router.state.location.search]).toEqual(['/tasks', { task: 12 }]);
    // Files only on a press of its own link, which closes the layer as it goes
    fireEvent.click(within(dialog).getByRole('link', { name: 'Open in Files' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('a file at an older version opens over the page at that version', async () => {
    serve();
    queryClient.setQueryData(fileQuery('f1').queryKey, file() as never);
    const router = at('/tasks', <FileViewerHost />);
    await act(async () => void (await run('files.view', { file: 'f1', version: 1 }, { via: 'click' })));
    const dialog = await screen.findByRole('dialog', { name: file().title });
    expect(within(dialog).getAllByRole('link', { name: 'Download' })[0]?.getAttribute('href')).toBe('/api/v2/files/f1/versions/1');
    expect(router.state.location.pathname).toBe('/tasks');
    await act(async () => void (await run('files.view', { file: null }, { via: 'click' })));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('from a chat, any file opens full screen over the page and stays on the page', async () => {
    serve();
    queryClient.setQueryData(fileQuery('f1').queryKey, file() as never);
    const router = at('/tasks', <FileViewerHost />);
    await act(async () => void (await run('files.preview', { file: 'f1' }, { via: 'click' })));
    const dialog = await screen.findByRole('dialog', { name: file().title });
    expect(within(dialog).getByRole('link', { name: 'Open in Files' }).getAttribute('href')).toBe('/library/files?file=f1');
    expect(router.state.location.pathname).toBe('/tasks');
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it("from a chat, a message's own file opens full screen from its address", async () => {
    serve();
    at('/tasks', <FileViewerHost />);
    const held = { url: '/api/v2/files/a1', mime: 'application/zip', name: 'beds.zip' };
    await act(async () => void (await run('files.preview', { file: 'a1', held }, { via: 'click' })));
    const dialog = await screen.findByRole('dialog', { name: 'beds.zip' });
    expect(within(dialog).getByText('ZIP')).toBeTruthy();
    expect(within(dialog).getAllByRole('link', { name: 'Download' })[0]?.getAttribute('href')).toBe('/api/v2/files/a1');
    expect(within(dialog).queryByRole('link', { name: 'Open in Files' })).toBeNull();
    await act(async () => void (await run('files.preview', { file: null }, { via: 'click' })));
  });

  it('a Library doc reads over the page as its words, with Library one press away', async () => {
    serve();
    queryClient.setQueryData(docQuery('doc1').queryKey, { id: 'doc1', title: 'Company Constitution', body: '# Company Constitution\n\nWe ship small.', version: 3 } as never);
    const router = at('/rules', <FileViewerHost />);
    await act(async () => void (await run('docs.preview', { doc: 'doc1' }, { via: 'click' })));
    const dialog = await screen.findByRole('dialog', { name: 'Company Constitution' });
    expect(within(dialog).getByText('We ship small.')).toBeTruthy();
    expect(within(dialog).getByRole('link', { name: 'Open in Library' }).getAttribute('href')).toBe('/library/doc1');
    expect(router.state.location.pathname).toBe('/rules');
    await act(async () => void (await run('docs.preview', { doc: null }, { via: 'click' })));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('a picture shows full size over the page, and closes @s77', async () => {
    serve();
    queryClient.setQueryData(fileQuery('f2').queryKey, file({ id: 'f2', title: 'Shelf photo', name: 'shelf.png', mime: 'image/png', library_kind: 'image' }) as never);
    const router = at('/tasks', <FileViewerHost />);
    await act(async () => void (await run('files.view', { file: 'f2' }, { via: 'click' })));
    expect(((await screen.findByAltText('Shelf photo')) as HTMLImageElement).getAttribute('src')).toBe('/api/v2/files/f2');
    expect(router.state.location.pathname).toBe('/tasks');
    await act(async () => void (await run('files.view', { file: null }, { via: 'click' })));
    await waitFor(() => expect(screen.queryByAltText('Shelf photo')).toBeNull());
  });
});

describe('bytes sent only as a download, that did not read', () => {
  const read = () => queryClient.fetchQuery({ ...heldFileQuery('/api/v2/mail/m1/attachments/a1', 'application/pdf', false), retry: false });

  it('of a stopped company is stopped, not a server error read again by itself', async () => {
    vi.stubGlobal('fetch', async () => new Response('This Tico company is stopped. Start it from Tico HQ.', { status: 503 }));
    const err = await read().catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).code).toBe('stopped');
  });

  it('with no answer is no answer, read again by itself', async () => {
    vi.stubGlobal('fetch', async () => {
      throw new TypeError('Failed to fetch');
    });
    const err = await read().catch((e: unknown) => e);
    expect([(err as ApiError).status, (err as ApiError).code]).toEqual([0, 'network']);
  });

  it.each([502, 504])('after a %i is read once more by itself, and only once', async (status) => {
    const bytes = heldFileQuery(`/api/v2/mail/m1/attachments/gateway-${status}`, 'application/pdf', false);
    const fetched = vi.fn(async () => new Response('Bad gateway', { status }));
    vi.stubGlobal('fetch', fetched);
    await expect(queryClient.fetchQuery(bytes)).rejects.toMatchObject({ status });
    expect(fetched).toHaveBeenCalledTimes(2);
  });
});

describe('a picture sent only as a download, shown in two places', () => {
  it('shares one address between its viewers, which goes only with the last, and holds the bytes for a while only', async () => {
    serve(() => new Response(new Blob([new Uint8Array([137, 80, 78, 71])]), { status: 200, headers: { 'Content-Type': 'application/octet-stream' } }));
    let made = 0;
    const revoked: string[] = [];
    const create = vi.spyOn(URL, 'createObjectURL').mockImplementation(() => `blob:shot-${++made}`);
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation((u: string) => void revoked.push(u));
    const url = '/api/v2/mail/m1/attachments/a2';
    const one = <Preview held mime="image/png" title="Shot" url={url} />;
    const first = render(<QueryClientProvider client={queryClient}>{one}</QueryClientProvider>);
    const second = render(<QueryClientProvider client={queryClient}>{one}</QueryClientProvider>);
    await waitFor(() => expect(screen.getAllByAltText('Shot').map((img) => img.getAttribute('src'))).toEqual(['blob:shot-1', 'blob:shot-1']));
    const held = queryClient.getQueryCache().find({ queryKey: heldFileQuery(url, 'image/png', false).queryKey });
    expect((held?.state.data as { blob: Blob } | undefined)?.blob.type).toBe('image/png');
    expect(held?.options.gcTime).toBeLessThanOrEqual(5 * 60_000);
    first.unmount();
    await act(async () => {});
    expect(revoked).toEqual([]);
    expect(screen.getByAltText('Shot').getAttribute('src')).toBe('blob:shot-1');
    second.unmount();
    await act(async () => {});
    expect([made, revoked]).toEqual([1, ['blob:shot-1']]);
    create.mockRestore();
    revoke.mockRestore();
  });
});

describe('unified Library Files (Starred, Docs, Pages, Relations)', () => {
  it('shows Starred group first above Today/Earlier and supports 1-click star toggle on files and docs', async () => {
    const now = new Date().toISOString();
    // a team's own older tag keyed `starred` is an ordinary tag: the built-in one is told by its kind
    const builtin = { id: 't-star', key: 'starred-1a2b', label: 'Starred', kind: 'builtin' };
    const sent = serve((url, method) => {
      if (url.includes('/api/v2/tags')) return { tags: [{ id: 't-old', key: 'starred', label: 'Shortlist', kind: '' }, builtin] };
      if (url.includes('/api/v2/doc-sources')) return { sources: [], next_cursor: null };
      if (url.includes('/api/v2/docs') && method === 'GET') {
        return {
          docs: [
            { id: 'doc-1', path: 'rules/constitution.md', title: 'Constitution', updated_at: now, updated_by_id: 'human:me', updated_by_name: 'Me', locked: false, starred: true, version: 1 },
            { id: 'doc-2', path: 'notes.md', title: 'Team notes', updated_at: now, updated_by_id: 'human:me', updated_by_name: 'Me', locked: false, starred: false, version: 1 },
          ],
          next_cursor: null,
        };
      }
      if (url.includes('/api/v2/docs/doc-2') && method === 'PATCH') {
        return { doc: { id: 'doc-2', path: 'notes.md', title: 'Team notes', body: '', updated_at: now, updated_by_id: 'human:me', updated_by_name: 'Me', created_by_id: 'human:me', created_at: now, created_by_name: 'Me', locked: false, starred: true, archived: false, version: 1 } };
      }
      if (url.includes('/api/v2/files/f2/tags') && method === 'POST') {
        return { file: 'f2', tags: [{ id: 't-star', key: 'starred-1a2b', label: 'Starred' }] };
      }
      if (url.includes('/api/v2/files')) {
        return {
          files: [
            file({ id: 'f1', title: 'Pinned brief', last_activity_at: now, tags: [{ id: 't-star', key: 'starred-1a2b', label: 'Starred' }], may_write: true }),
            file({ id: 'f3', title: 'Old shortlist', last_activity_at: now, tags: [{ id: 't-old', key: 'starred', label: 'Shortlist' }], may_write: true }),
            file({ id: 'f2', title: 'Draft report', last_activity_at: now, tags: [], may_write: true }),
          ],
          has_more: false,
          next_cursor: null,
        };
      }
      return {};
    });

    at('/library/files', <FilesPage search={{}} />);
    const list = await screen.findByRole('list', { name: 'Files' });
    await waitFor(() => expect(within(list).getByText('Constitution')).toBeTruthy());
    const headings = [...list.querySelectorAll('h3, .stage-head')].map((el) => el.textContent);
    expect(headings.some((h) => h?.includes('Starred'))).toBe(true);
    expect(headings.findIndex((h) => h?.includes('Starred'))).toBeLessThan(headings.findIndex((h) => h?.includes('Today')));

    expect(screen.getByRole('button', { name: 'Unstar Pinned brief' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Star Old shortlist' })).toBeTruthy();
    expect(within(list).getByText('Shortlist')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Star Draft report' }));
    await waitFor(() => expect(sent.find((s) => s.url.includes('/api/v2/files/f2/tags') && s.method === 'POST')?.body).toEqual({ add: ['starred-1a2b'] }));

    fireEvent.click(screen.getByRole('button', { name: 'Star Team notes' }));
    await waitFor(() => expect(sent.some((s) => s.url.includes('/api/v2/docs/doc-2') && s.method === 'PATCH')).toBe(true));
  });

  it('names what a file is linked to once, and not the maker its face shows', async () => {
    const link = (target: string, role: string, name: string) => ({ target, role, name, by: 'bot:b1', at: '2026-11-01T00:00:00Z' });
    serve((url) => {
      if (url.includes('/api/v2/tags')) return { tags: [] };
      if (url.includes('/api/v2/doc-sources')) return { sources: [], next_cursor: null };
      if (url.includes('/api/v2/docs')) return { docs: [], next_cursor: null };
      if (url.includes('/api/v2/files'))
        return {
          files: [
            file({
              id: 'f1',
              title: 'Launch plan',
              bot: 'b1',
              bot_name: 'Ada',
              last_activity_at: new Date().toISOString(),
              links: [link('bot:b1', 'writer', 'Ada'), link('bot:b1', 'plan', 'Ada'), link('entity:e1', 'client', 'Acme'), link('entity:e1', 'related', 'Acme')],
            }),
          ],
          has_more: false,
          next_cursor: null,
        };
      return {};
    });
    at('/library/files', <FilesPage search={{}} />);
    const list = await screen.findByRole('list', { name: 'Files' });
    await waitFor(() => expect(within(list).getAllByText('Acme')).toHaveLength(1));
    expect(within(list).queryByText('Ada')).toBeNull();
  });

  it('finds an archived doc by its title in the archived list, never the searches, and Restore brings it back', async () => {
    const now = new Date().toISOString();
    const doc = (id: string, title: string) => ({ id, path: `${id}.md`, title, updated_at: now, updated_by_id: 'human:me', updated_by_name: 'Me', locked: false, starred: false, version: 2 });
    const sent = serve((url, method) => {
      if (url.includes('/api/v2/tags')) return { tags: [] };
      if (method === 'GET') return { docs: [doc('d1', 'Old plan'), doc('d2', 'Old notes')], next_cursor: null };
      return { doc: { ...doc('d1', 'Old plan'), body: '', archived: false } };
    });
    at('/library/files?kind=doc&archived=1&q=plan', <FilesPage search={{ kind: 'doc', archived: 1, q: 'plan' }} />);
    const list = await screen.findByRole('list', { name: 'Files' });
    await waitFor(() => expect(within(list).getByText('Old plan')).toBeTruthy());
    expect(within(list).queryByText('Old notes')).toBeNull();
    expect(sent.some((s) => s.url.includes('search'))).toBe(false);
    fireEvent.click(within(list).getByRole('button', { name: 'More' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Restore' }));
    await waitFor(() => expect(sent.find((s) => s.method === 'PATCH')).toMatchObject({ url: '/api/v2/docs/d1', body: { version: 2, archived: false } }));
  });

  it('reads a doc search scoped to the kind and the star on the server, and stars a writable file found', async () => {
    const builtin = { id: 't-star', key: 'starred-1a2b', label: 'Starred', kind: 'builtin' };
    const sent = serve((url) => {
      if (url.includes('/api/v2/tags')) return { tags: [builtin] };
      if (url.includes('/api/v2/docs/search')) return { results: [{ type: 'internal', id: 'd1', path: 'plan.md', title: 'Starred plan', section: '', anchor: '', excerpt: '', score: 1 }] };
      return { results: [{ id: 'f1', title: 'Plan sheet', library_kind: 'document', tags: [], may_write: true }] };
    });
    at('/library/files?kind=doc&tag=starred-1a2b&q=plan', <FilesPage search={{ kind: 'doc', tag: 'starred-1a2b', q: 'plan' }} />);
    expect(await screen.findByText('Starred plan')).toBeTruthy();
    expect(sent.filter((s) => s.url.includes('/docs/search')).map((s) => s.url)).toEqual(['/api/v2/docs/search?q=plan&limit=30&only=internal&starred=true']);
    cleanup();
    queryClient.removeQueries({ queryKey: ['docs'] });
    at('/library/files?q=plan', <FilesPage search={{ q: 'plan' }} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Star Plan sheet' }));
    await waitFor(() => expect(sent.find((s) => s.method === 'POST')).toMatchObject({ url: '/api/v2/files/f1/tags', body: { add: ['starred-1a2b'] } }));
  });

  it('asks for a failed next page again only when Try again is pressed', async () => {
    let second = 0;
    serve((url) => {
      if (url.includes('/api/v2/tags')) return { tags: [] };
      if (url.includes('/doc-sources')) return { sources: [] };
      if (url.includes('cursor=c2')) {
        second++;
        return new Response(null, { status: 500 });
      }
      return { files: [file({ title: 'First page file' })], has_more: true, next_cursor: 'c2' };
    });
    at('/library/files?kind=document', <FilesPage search={{ kind: 'document' }} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(second).toBe(2));
    // the second failure has settled: nothing is being read and Try again is back, with no third ask behind it
    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(second).toBe(2);
  });

  it('shows relations in FilePage side facts', async () => {
    serve((url) => {
      if (url.includes('/versions')) return { file: 'f1', versions: [version(2, true)] };
      if (url.includes('/tags')) return { tags: [] };
      return 'Hello';
    });
    queryClient.setQueryData(
      fileQuery('f1').queryKey,
      file({
        links: [{ target: 'task:42', role: 'related', name: 'D-42 Ship merge', by: 'human:me', at: '2026-11-01T00:00:00Z' }],
      }) as never,
    );
    at('/library/files?file=f1', <FilesPage search={{ file: 'f1' }} />);
    const relLink = await screen.findByRole('link', { name: 'D-42 Ship merge' });
    expect(relLink.getAttribute('href')).toBe('/task/42');
  });
});
