import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { clearHeld, connectionChanged } from '@/data/held';
import { docQuery, docVersionsQuery, restoreDoc, saveDoc, starDoc, type Doc } from './queries';

/* FV-17 bug 5: saving a doc while an earlier save of it is still on the wire. The cache never shows a version the
   server has not given, saves of one doc go out one at a time, a save made on the version our own earlier save moved
   past is sent on the version it moved to, an earlier answer never covers a later edit, and the version list is read
   again after a save and a restore. Made-up docs only. */

interface Sent {
  url: string;
  method: string;
  body: { version?: number; title?: string; body?: string } | null;
  answer: (status: number, body: unknown) => void;
}
let sent: Sent[];

beforeEach(() => {
  sent = [];
  vi.stubGlobal('fetch', (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    return new Promise<Response>((resolve) => {
      sent.push({
        url: String(url),
        method,
        body: typeof init?.body === 'string' ? JSON.parse(init.body) : null,
        answer: (status, body) => resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })),
      });
    });
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

// two turns of the event loop: a save's queued send and its answer's handling both land
const turns = async () => {
  await new Promise((r) => setTimeout(r, 0));
  await new Promise((r) => setTimeout(r, 0));
};
const doc = (version: number, over: Partial<Doc> = {}): Doc =>
  ({ id: 'd1', title: 'Plan', body: 'Text', path: '', version, locked: false, archived: false, updated_at: '', updated_by_id: '', updated_by_name: '', ...over }) as Doc;
const shown = () => queryClient.getQueryData<Doc>(docQuery('d1').queryKey);
const patches = () => sent.filter((s) => s.method === 'PATCH');

describe('saveDoc', () => {
  it('shows the change at once but never a version the server has not given', async () => {
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const saved = saveDoc('d1', { version: 3, title: 'Plan B' });
    expect(shown()).toMatchObject({ title: 'Plan B', version: 3 });
    await turns();
    patches()[0]!.answer(200, { doc: doc(4, { title: 'Plan B' }) });
    await saved;
    expect(shown()).toMatchObject({ title: 'Plan B', version: 4 });
  });

  it('sends a second save only after the first, on the version the first one made, and keeps both edits', async () => {
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    // a rename, then text typed from the same version 3 before the rename was answered
    const first = saveDoc('d1', { version: 3, title: 'Plan B' });
    const second = saveDoc('d1', { version: 3, title: undefined, body: 'New text' });
    expect(shown()).toMatchObject({ title: 'Plan B', body: 'New text', version: 3 });
    await turns();
    expect(patches().map((p) => p.body)).toEqual([{ version: 3, title: 'Plan B' }]);

    patches()[0]!.answer(200, { doc: doc(4, { title: 'Plan B' }) });
    await first;
    await turns();
    // the first answer does not cover the text still on its way
    expect(shown()).toMatchObject({ title: 'Plan B', body: 'New text', version: 4 });
    expect(patches().map((p) => p.body)).toEqual([
      { version: 3, title: 'Plan B' },
      { version: 4, body: 'New text' },
    ]);

    patches()[1]!.answer(200, { doc: doc(5, { title: 'Plan B', body: 'New text' }) });
    await second;
    expect(shown()).toMatchObject({ title: 'Plan B', body: 'New text', version: 5 });
  });

  it('still sends an edit made on a version someone else changed as it was, so the server refuses it', async () => {
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const first = saveDoc('d1', { version: 3, title: 'Plan B' });
    await turns();
    patches()[0]!.answer(200, { doc: doc(4, { title: 'Plan B' }) });
    await first;
    // version 2 was never ours to move on from
    const stale = saveDoc('d1', { version: 2, body: 'Old copy' });
    await turns();
    expect(patches()[1]!.body).toEqual({ version: 2, body: 'Old copy' });
    patches()[1]!.answer(409, { error: { code: 'stale_version', message: 'Changed meanwhile' } });
    await expect(stale).rejects.toBeTruthy();
  });

  it('keeps a newer doc already shown when an older answer lands', async () => {
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const saved = saveDoc('d1', { version: 3, title: 'Plan B' });
    await turns();
    // the stream brought a newer version first
    queryClient.setQueryData(docQuery('d1').queryKey, doc(6, { title: 'Plan C' }));
    patches()[0]!.answer(200, { doc: doc(4, { title: 'Plan B' }) });
    await saved;
    expect(shown()).toMatchObject({ title: 'Plan C', version: 6 });
  });

  it('reads the version list again after a save and after a restore', async () => {
    const versions = docVersionsQuery('d1').queryKey;
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    queryClient.setQueryData(versions, []);
    const saved = saveDoc('d1', { version: 3, body: 'New text' });
    await turns();
    patches()[0]!.answer(200, { doc: doc(4, { body: 'New text' }) });
    await saved;
    expect(queryClient.getQueryState(versions)?.isInvalidated).toBe(true);

    queryClient.setQueryData(versions, []);
    const restored = restoreDoc('d1', 2);
    await turns();
    sent.find((s) => s.url.endsWith('/restore'))!.answer(200, { doc: doc(5) });
    await restored;
    expect(queryClient.getQueryState(versions)?.isInvalidated).toBe(true);
  });

  it('never sends a queued save after a sign-out, under whoever is signed in then', async () => {
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const first = saveDoc('d1', { version: 3, title: 'Plan B' });
    const second = saveDoc('d1', { version: 3, body: 'Private text' });
    await turns();
    clearHeld(); // signed out while the first save was on the wire
    patches()[0]!.answer(200, { doc: doc(4, { title: 'Plan B' }) });
    await first;
    await expect(second).rejects.toBeTruthy();
    await turns();
    expect(patches()).toHaveLength(1);
  });

  it('keeps saves in order when one is refused offline while the one before it is still on the wire', async () => {
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const first = saveDoc('d1', { version: 3, title: 'Plan B' });
    await turns();
    connectionChanged('offline');
    await expect(saveDoc('d1', { version: 3, body: 'Typed offline' })).rejects.toBeTruthy();
    connectionChanged('live');
    const third = saveDoc('d1', { version: 3, body: 'Typed again' });
    await turns();
    expect(patches()).toHaveLength(1); // the third waits for the first
    patches()[0]!.answer(200, { doc: doc(4, { title: 'Plan B' }) });
    await first;
    await turns();
    expect(patches()[1]!.body).toEqual({ version: 4, body: 'Typed again' });
    patches()[1]!.answer(200, { doc: doc(5, { title: 'Plan B', body: 'Typed again' }) });
    await third;
  });

  it('does not queue a new session\'s save behind a signed-out one, nor read versions for the old one', async () => {
    const versions = docVersionsQuery('d1').queryKey;
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const old = saveDoc('d1', { version: 3, title: 'Plan B' });
    await turns();
    clearHeld(); // signed out, and someone signs in on the same page
    queryClient.clear();
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const fresh = saveDoc('d1', { version: 3, body: 'Their text' });
    await turns();
    expect(patches().map((p) => p.body)).toEqual([
      { version: 3, title: 'Plan B' },
      { version: 3, body: 'Their text' },
    ]);
    patches()[1]!.answer(200, { doc: doc(4, { body: 'Their text' }) });
    await fresh;
    queryClient.setQueryData(versions, []);
    patches()[0]!.answer(200, { doc: doc(5, { title: 'Plan B' }) });
    await old;
    await turns();
    expect(queryClient.getQueryState(versions)?.isInvalidated).toBe(false);
  });

  it('a restore answered after a sign-out reads no versions for the new session', async () => {
    const versions = docVersionsQuery('d1').queryKey;
    const restored = restoreDoc('d1', 2);
    await turns();
    clearHeld();
    queryClient.clear();
    queryClient.setQueryData(versions, []);
    sent.find((s) => s.url.endsWith('/restore'))!.answer(200, { doc: doc(5) });
    await restored;
    await turns();
    expect(queryClient.getQueryState(versions)?.isInvalidated).toBe(false);
  });
});

describe('starDoc', () => {
  it('sends stars one at a time, so the last click wins, and settles only the star into a newer doc', async () => {
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const star = starDoc('d1', 3, true);
    const unstar = starDoc('d1', 3, false);
    await turns();
    expect(patches().map((p) => p.body)).toEqual([{ version: 3, starred: true }]);
    queryClient.setQueryData(docQuery('d1').queryKey, doc(4, { body: 'Newer text' }));
    patches()[0]!.answer(200, { doc: doc(3, { starred: true }) });
    await star;
    expect(shown()).toMatchObject({ version: 4, body: 'Newer text', starred: true });
    await turns();
    expect(patches().map((p) => p.body)).toEqual([{ version: 3, starred: true }, { version: 3, starred: false }]);
    patches()[1]!.answer(200, { doc: doc(3, { starred: false }) });
    await unstar;
  });

  it('never sends a queued star after a sign-out, under whoever is signed in then', async () => {
    queryClient.setQueryData(docQuery('d1').queryKey, doc(3));
    const first = starDoc('d1', 3, true);
    const second = starDoc('d1', 3, false);
    await turns();
    clearHeld(); // signed out while the first star was on the wire
    patches()[0]!.answer(200, { doc: doc(3, { starred: true }) });
    await first;
    await expect(second).rejects.toBeTruthy();
    await turns();
    expect(patches()).toHaveLength(1);
  });
});
