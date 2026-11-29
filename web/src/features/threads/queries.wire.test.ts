import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import {
  addPeople,
  archiveMail,
  archiveUpdates,
  archivedQuery,
  browseQuery,
  catchUpQuery,
  chatQuery,
  followThread,
  markUpdatesRead,
  membersQuery,
  openEarlier,
  readAll,
  replyMail,
  removeMember,
  renameThread,
  teamThreadQuery,
  textListQuery,
  textQuery,
  textsBySenderQuery,
  threadListQuery,
  threadSearchQuery,
  updateListQuery,
} from './queries';

/* What the typed thread, text and update calls (operation, src/api/client.ts) put on the wire: the same method, URL,
   body and Idempotency-Key the hand-built `api` calls sent before them, path parts encoded once, but for the write
   whose spec takes no body (open-earlier). */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let sent: { method: string; url: string; body: unknown; key: string | null }[];
let answer: (url: string) => unknown;

beforeEach(() => {
  sent = [];
  answer = () => ({});
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null);
    sent.push({ method: init?.method ?? 'GET', url, body, key: new Headers(init?.headers).get('Idempotency-Key') });
    return ok(answer(url));
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const noKeys = () => sent.map(({ key: _key, ...s }) => s);

describe('thread reads by operation', () => {
  it('reads the list, a search with and without words, and the Catch up count', async () => {
    answer = (url) => (url.includes('catch-up') ? { count: 0, ids: [], mentions: [] } : url.includes('search') ? { messages: [] } : { threads: [] });
    await queryClient.fetchInfiniteQuery(threadListQuery);
    await queryClient.fetchQuery(threadSearchQuery('a b', 5));
    await queryClient.fetchQuery(threadSearchQuery('', 5));
    await queryClient.fetchQuery(catchUpQuery);
    expect(urls()).toEqual([
      'GET /api/v2/threads?sort=recent&limit=50',
      'GET /api/v2/threads/search?q=a+b&limit=5',
      'GET /api/v2/threads/search?limit=5',
      'GET /api/v2/threads/catch-up/count',
    ]);
    expect(sent.every((s) => s.key === null)).toBe(true);
  });

  it('reads a thread, a DM (the private one too) and a team Home by their paths', async () => {
    answer = () => ({ id: 't1', title: 'x', audience: 'members' });
    await queryClient.fetchQuery(chatQuery('thread:t/1'));
    await queryClient.fetchQuery(chatQuery('agent:growth'));
    await queryClient.fetchQuery(chatQuery('agent:growth', 'private'));
    await queryClient.fetchQuery(teamThreadQuery('g1'));
    expect(urls()).toEqual([
      'GET /api/v2/threads/t%2F1',
      'GET /api/v2/threads/dm?with=bot%3Agrowth',
      'GET /api/v2/threads/dm?with=bot%3Agrowth&private=true',
      'GET /api/v2/threads/home/group%3Ag1',
    ]);
  });

  it('reads members, Browse (words left out when none) and Archived a page at a time', async () => {
    answer = (url) => (url.includes('/members') ? { members: [], next_cursor: 'm2' } : { threads: [], next_cursor: null });
    await queryClient.fetchInfiniteQuery({ ...membersQuery('t 1'), pages: 2, getNextPageParam: (last) => last.next_cursor ?? undefined });
    await queryClient.fetchInfiniteQuery(browseQuery(''));
    await queryClient.fetchInfiniteQuery(browseQuery('hiring'));
    await queryClient.fetchInfiniteQuery(archivedQuery);
    expect(urls()).toEqual([
      'GET /api/v2/threads/t%201/members?limit=200',
      'GET /api/v2/threads/t%201/members?limit=200&cursor=m2',
      'GET /api/v2/threads/browse?limit=50',
      'GET /api/v2/threads/browse?limit=50&q=hiring',
      'GET /api/v2/threads/archived?limit=50',
    ]);
  });
});

describe('texts by operation', () => {
  it('reads texts by sender, and dates each text from the epoch seconds the server sends', async () => {
    answer = () => ({ messages: [{ message_id: 'm1', kind: 'sms', received_at: 1795253400, from: '+1 555 0100' }], next: 7 });
    const page = await queryClient.fetchInfiniteQuery(textListQuery);
    await queryClient.fetchInfiniteQuery(textsBySenderQuery('+1 555'));
    expect(urls()).toEqual(['GET /api/v2/inbound/messages?kind=sms&limit=50', 'GET /api/v2/inbound/messages?kind=sms&from=%2B1+555&limit=50']);
    expect(page.pages[0]).toEqual({ messages: [{ message_id: 'm1', kind: 'sms', received_at: '2026-11-21T09:30:00.000Z', from: '+1 555 0100' }], next: 7 });
  });

  it("reads a text's body in parts, the first without an offset", async () => {
    answer = (url) => (url.includes('offset') ? { text: ' two', next_offset: null } : { text: 'one', next_offset: 3 });
    await expect(queryClient.fetchQuery(textQuery('ses:msg:1'))).resolves.toEqual({ text: 'one two' });
    expect(urls()).toEqual(['GET /api/v2/inbound/messages/ses%3Amsg%3A1', 'GET /api/v2/inbound/messages/ses%3Amsg%3A1?offset=3']);
  });
});

describe('updates by operation', () => {
  it('reads each tab with its own query', async () => {
    answer = () => ({ updates: [], unread: 0, next_before: null });
    for (const tab of ['all', 'daily', 'archive'] as const) await queryClient.fetchInfiniteQuery(updateListQuery(tab));
    expect(urls()).toEqual(['GET /api/v2/updates?limit=50', 'GET /api/v2/updates?kind=daily&limit=50', 'GET /api/v2/updates?archive=true&limit=50']);
  });

  it('marks read and archives with their bodies and a fresh Idempotency-Key', async () => {
    await markUpdatesRead(['u1'], false);
    await markUpdatesRead('all');
    await archiveUpdates(['u1']);
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/updates/read', body: { ids: ['u1'], read: false } },
      { method: 'POST', url: '/api/v2/updates/read', body: { all: true } },
      { method: 'POST', url: '/api/v2/updates/archive', body: { ids: ['u1'], archived: true } },
    ]);
    expect(sent.every((s) => !!s.key)).toBe(true);
  });
});

describe('thread writes by operation', () => {
  it('renames, adds people, reads all, follows and removes a member, each with its key', async () => {
    await renameThread('t 1', 'Launch');
    await addPeople('t1', ['bot:a', 'human:b']);
    await readAll(['t1']);
    await followThread('t1', 'mentions');
    await removeMember('t1', 'human:b');
    expect(noKeys()).toEqual([
      { method: 'PATCH', url: '/api/v2/threads/t%201', body: { title: 'Launch' } },
      { method: 'POST', url: '/api/v2/threads/t1/members', body: { actor: 'bot:a' } },
      { method: 'POST', url: '/api/v2/threads/t1/members', body: { actor: 'human:b' } },
      { method: 'POST', url: '/api/v2/threads/t1/read-all', body: {} },
      { method: 'PUT', url: '/api/v2/threads/t1/follow', body: { notify: 'mentions' } },
      { method: 'DELETE', url: '/api/v2/threads/t1/members/human%3Ab', body: null },
    ]);
    const keys = sent.map((s) => s.key ?? '');
    expect(keys[1]).toMatch(/:bot:a$/);
    expect(keys[2]).toMatch(/:human:b$/);
    expect(keys[3]).toMatch(/:t1$/);
  });

  it('replies in a mail thread: drafts it, then sends that draft into the thread the draft names, under the :send key', async () => {
    answer = (url) => (url === '/api/v2/mail/drafts' ? { draft: 'dr1', thread: 'th-gmail' } : { send: { id: 's1' } });
    await replyMail('ops@acme.example', 'th1', 'Thanks, Friday works.');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/mail/drafts', body: { mailbox: 'ops@acme.example', body: 'Thanks, Friday works.', reply_to: 'th1' } },
      { method: 'POST', url: '/api/v2/email/sends', body: { mailbox: 'ops@acme.example', draft_id: 'dr1', thread_id: 'th-gmail' } },
    ]);
    expect(sent[0]?.key).toBeTruthy();
    expect(sent[1]?.key).toBe(`${sent[0]?.key}:send`);
  });

  it("sends a reply into the caller's thread when the draft names none", async () => {
    answer = (url) => (url === '/api/v2/mail/drafts' ? { draft: 'dr2' } : { send: { id: 's2' } });
    await replyMail('ops@acme.example', 'th1', 'Noted.');
    expect(sent[1]).toMatchObject({ method: 'POST', url: '/api/v2/email/sends', body: { mailbox: 'ops@acme.example', draft_id: 'dr2', thread_id: 'th1' } });
  });

  it('organizes mail with its action, and opens earlier messages with no body (the spec takes none)', async () => {
    answer = (url) => (url.includes('open-earlier') ? { home: 't1', messages: 2 } : { ok: true });
    await archiveMail('ops@acme.example', 'th1', ['l1', 'l2']);
    await openEarlier('t1');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/mail/messages/organize', body: { mailbox: 'ops@acme.example', action: 'archive', ids: ['l1', 'l2'] } },
      { method: 'POST', url: '/api/v2/threads/t1/open-earlier', body: null },
    ]);
    expect(sent[0]?.key).toBeTruthy();
  });
});
