import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { queryClient } from '@/data';
import { catchUpQuery, keepInboxFirstPage, mailFindQuery, readAll, replyMail, type CatchUpCount } from './queries';

// Made-up threads only.
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

describe("Catch up's count", () => {
  it('is read from the count route, not the page of cards', async () => {
    const asked: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      asked.push(new URL(String(url), 'http://x').pathname);
      return new Response(JSON.stringify({ count: 0, ids: [], mentions: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    await queryClient.fetchQuery(catchUpQuery);
    expect(asked).toEqual(['/api/v2/threads/catch-up/count']);
  });

  it('Mark read takes the threads out of the count, its roots and its mentions at once', async () => {
    let release!: () => void;
    const held = new Promise<void>((r) => (release = r));
    vi.stubGlobal('fetch', async () => {
      await held;
      return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    queryClient.setQueryData<CatchUpCount>(catchUpQuery.queryKey, {
      count: 3,
      ids: ['t1', 't2', 't3'],
      mentions: [{ id: 't1', audience: 'members' }, { id: 't3', audience: 'members' }],
      dms: [{ id: 't2', with: 'human:ana' }, { id: 't3', with: 'human:jo' }],
    });
    const done = readAll(['t1', 't2']);
    await vi.waitFor(() => expect(queryClient.getQueryData<CatchUpCount>(catchUpQuery.queryKey)?.count).toBe(1));
    expect(queryClient.getQueryData(catchUpQuery.queryKey)).toEqual({
      count: 1,
      ids: ['t3'],
      mentions: [{ id: 't3', audience: 'members' }],
      dms: [{ id: 't3', with: 'human:jo' }],
    });
    release();
    await done;
  });
});

it('keeps a refused mailbox preview hidden when leaving its paged Mail view', async () => {
  const box = 'team@example.test';
  const read = mailFindQuery(box);
  const denied = new ApiError(403, 'forbidden', 'No access', false);
  queryClient.setQueryData(read.queryKey, {
    pages: [{ messages: [], next_cursor: 'p2' }, { messages: [], next_cursor: null }],
    pageParams: [null, 'p2'],
  });
  await expect(queryClient.fetchInfiniteQuery({
    ...read,
    queryFn: () => Promise.reject(denied),
    staleTime: 0,
    retry: false,
  })).rejects.toBe(denied);

  keepInboxFirstPage(box);
  expect(queryClient.getQueryState(read.queryKey)?.error).toBe(denied);
});

describe('a mail reply', () => {
  const sent: { url: string; body: unknown; key: string | null }[] = [];
  const stub = (draft: object) => {
    sent.length = 0;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      sent.push({ url, body: JSON.parse(String(init?.body)), key: new Headers(init?.headers).get('Idempotency-Key') });
      const answer = url === '/api/v2/mail/drafts' ? draft : { send: { id: 's1' } };
      return new Response(JSON.stringify(answer), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
  };

  it('drafts it, then sends that draft into the thread the draft names, under the :send key so a retry sends once', async () => {
    stub({ draft: 'dr1', thread: 'th-gmail' });
    await replyMail('ops@acme.example', 'th1', 'Thanks, Friday works.');
    expect(sent.map(({ key: _key, ...s }) => s)).toEqual([
      { url: '/api/v2/mail/drafts', body: { mailbox: 'ops@acme.example', body: 'Thanks, Friday works.', reply_to: 'th1' } },
      { url: '/api/v2/email/sends', body: { mailbox: 'ops@acme.example', draft_id: 'dr1', thread_id: 'th-gmail' } },
    ]);
    expect(sent[0]?.key).toBeTruthy();
    expect(sent[1]?.key).toBe(`${sent[0]?.key}:send`);
  });

  it("sends into the caller's thread when the draft names none", async () => {
    stub({ draft: 'dr2' });
    await replyMail('ops@acme.example', 'th1', 'Noted.');
    expect(sent[1]).toMatchObject({ url: '/api/v2/email/sends', body: { draft_id: 'dr2', thread_id: 'th1' } });
  });
});
