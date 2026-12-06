import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { sendMessage, ticoRoomQuery } from '@/conversation';
import { queryClient } from '@/data';

// A message to Tico names the thread it was written in; Main (the room) names none, as the server's default.

let sent: { url: string; body: unknown }[] = [];

beforeEach(() => {
  sent = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') sent.push({ url: String(url), body: JSON.parse(String(init.body)) });
    return new Response(JSON.stringify({ id: 'm1', body: 'x' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  queryClient.setQueryData(ticoRoomQuery.queryKey, 'room1');
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

it('sends to the open thread, and to Main without naming it', async () => {
  await sendMessage({ id: 'th2', variant: 'tico', text: 'Find flights', me: 'human:me', from: null });
  await sendMessage({ id: 'room1', variant: 'tico', text: 'Hi', me: 'human:me', from: null });
  expect(sent).toEqual([
    { url: '/api/v2/assistant/messages', body: { text: 'Find flights', thread: 'th2' } },
    { url: '/api/v2/assistant/messages', body: { text: 'Hi' } },
  ]);
});
