import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { NEW } from './model';
import { asstThreadsKey } from './queries';
import { startThread } from './start';
import { newThreadTitleNow, openNow, setNewThreadTitle, setOpenNow } from './state';

// A thread starts once per draft, however often its box is drawn again or sent from meanwhile; a failed start is tried
// again under the same idempotency key; the new thread opens only if New thread still shows.

type Answer = { status: number; body: unknown };
let posts: { key: string | null; body: unknown }[] = [];
let answers: ((a: Answer) => void)[] = [];

beforeEach(() => {
  posts = [];
  answers = [];
  vi.stubGlobal('fetch', (url: string, init?: RequestInit) => {
    if (init?.method !== 'POST' || !String(url).endsWith('/api/v2/assistant/threads')) return Promise.resolve(new Response('{}', { status: 404 }));
    posts.push({ key: new Headers(init.headers).get('Idempotency-Key'), body: JSON.parse(String(init.body)) });
    return new Promise<Response>((done) => answers.push((a) => done(new Response(JSON.stringify(a.body), { status: a.status, headers: { 'Content-Type': 'application/json' } }))));
  });
  setOpenNow(NEW);
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
  setOpenNow(null);
  setNewThreadTitle('');
});

const settle = () => new Promise((r) => setTimeout(r, 0));

it('one start for a draft sent twice while on its way; untitled; it opens and the message goes once', async () => {
  const sent: string[] = [];
  const first = startThread('tico:new', 'Find flights to Lisbon', (id) => sent.push(id));
  const again = startThread('tico:new', 'Find flights to Lisbon', (id) => sent.push(id));
  await settle();
  expect(again).toBe(first);
  expect(posts).toHaveLength(1);
  expect(posts[0]!.body).toEqual({});
  answers[0]!({ status: 200, body: { id: 'th9', title: '' } });
  expect(await first).toBe(true);
  expect(sent).toEqual(['th9']);
  expect(openNow()).toBe('th9');
  // named on this device after its first message until the server names it
  expect(queryClient.getQueryData<{ id: string; title: string }[]>(asstThreadsKey(false))?.[0]).toMatchObject({ id: 'th9', title: 'Find flights to Lisbon' });
});

it('a failed start is tried again under the same key; a later start gets a new one', async () => {
  const sent: string[] = [];
  const failed = startThread('tico:new', 'Plan the offsite', (id) => sent.push(id));
  await settle();
  answers[0]!({ status: 403, body: { detail: 'no' } });
  expect(await failed).toBe(false);
  expect(sent).toEqual([]);
  const retried = startThread('tico:new', 'Plan the offsite', (id) => sent.push(id));
  await settle();
  expect(posts[1]!.key).toBe(posts[0]!.key);
  answers[1]!({ status: 200, body: { id: 'th1', title: '' } });
  expect(await retried).toBe(true);
  setOpenNow(NEW);
  void startThread('tico:new', 'Another', () => {});
  await settle();
  expect(posts[2]!.key).not.toBe(posts[0]!.key);
});

it('the person moved on meanwhile: the thread does not take over, and the message still goes', async () => {
  const sent: string[] = [];
  const run = startThread('draft-3', 'Draft the memo', (id) => sent.push(id));
  await settle();
  setOpenNow(null);
  answers[0]!({ status: 200, body: { id: 'th5', title: '' } });
  expect(await run).toBe(true);
  expect(openNow()).toBe(null);
  expect(sent).toEqual(['th5']);
});

it('sends a title typed on New thread before the first message and clears the draft title once created', async () => {
  setNewThreadTitle('Q4 pricing');
  const sent: string[] = [];
  const run = startThread('draft-title', 'Compare tier margins', (id) => sent.push(id));
  await settle();
  expect(posts).toHaveLength(1);
  expect(posts[0]!.body).toEqual({ title: 'Q4 pricing' });
  answers[0]!({ status: 200, body: { id: 'th7', title: 'Q4 pricing' } });
  expect(await run).toBe(true);
  expect(sent).toEqual(['th7']);
  expect(newThreadTitleNow()).toBe('');
  expect(queryClient.getQueryData<{ id: string; title: string }[]>(asstThreadsKey(false))?.[0]).toMatchObject({ id: 'th7', title: 'Q4 pricing' });
});
