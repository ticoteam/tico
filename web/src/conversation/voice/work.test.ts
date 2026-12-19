import { afterEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { dispatch } from '@/live/patch';
import { work } from './work';

const to = { room: 'mine', title: 'Tico', assistant: true, agent: 'bot:assistant' };
const access = (id: string) => ({
  kind: 'access',
  id: 'access:' + id,
  line: 'Read the launch notes',
  item_version: 'v1',
  access: { id, state: 'open', subject: 'bot:writer', subject_name: 'Writer', resource_type: 'page', resource_name: 'Launch', level: 'read' },
});

function session(assistant = true) {
  const controller = new AbortController();
  const update = vi.fn();
  const items = [access('a'), access('b')];
  const posts: { url: string; body: unknown }[] = [];
  vi.stubGlobal('fetch', async (url: string, opts: RequestInit) => {
    if (opts.method === 'POST') {
      posts.push({ url, body: JSON.parse(String(opts.body)) });
      return Response.json({ state: 'granted', level: 'read' });
    }
    if (!assistant) throw Error('No queue in agent chats');
    return Response.json({ items });
  });
  return { items, update, posts, controller, ...work({ ...to, assistant }, controller.signal, update) };
}

afterEach(() => {
  vi.unstubAllGlobals();
  queryClient.clear();
});

it('binds a spoken decision to the read-back and skips a changed permission in a batch', async () => {
  const s = session();
  await s.opening();
  const ids = s.items.map((it) => it.id);
  s.heard('Yep');
  await s.call('focus', { ids });
  expect(await s.call('decide', {})).toHaveProperty('error');
  expect(s.posts).toEqual([]);
  await s.call('focus', { ids });
  s.items[1]!.access.level = 'read_write';
  s.heard('Yes, please!');
  await s.call('decide', {});
  await s.call('decide', {});
  expect(s.posts.map((p) => p.url)).toEqual(['/api/v2/access-requests/a/grant']);
  s.controller.abort();
});

it('never accepts injected items, a qualified yes or a decision after hangup', async () => {
  const s = session();
  await s.opening();
  await expect(s.call('focus', { ids: ['other'] })).rejects.toThrow();
  await s.call('focus', { ids: ['access:a'] });
  s.heard('Yes but only after the launch.');
  expect(await s.call('decide', {})).toHaveProperty('error');
  await s.call('focus', { ids: ['access:a'] });
  s.heard('Yes');
  s.controller.abort();
  await expect(s.call('decide', {})).rejects.toThrow();
  expect(s.posts).toEqual([]);
});

it('sends the spoken instruction once to the original thread and reads back only its agent reply', async () => {
  const s = session();
  await s.opening();
  await s.call('delegate', {});
  s.heard('Check my schedule.');
  await s.call('delegate', {});
  await s.call('delegate', {});
  expect(s.posts).toEqual([{ url: '/api/v2/assistant/messages', body: { text: 'Check my schedule.', thread: 'mine' } }]);
  const message = { id: 'reply', sender_id: to.agent, body: 'Free at three' };
  dispatch('messages', [{ thread_id: 'other', message }]);
  expect(s.update).not.toHaveBeenCalled();
  dispatch('messages', [{ thread_id: 'mine', message }]);
  expect(s.update).toHaveBeenCalledWith(expect.stringContaining('Free at three'));
  s.controller.abort();
});

it('keeps an agent DM separate from the Assistant queue', async () => {
  const s = session(false);
  expect(JSON.parse(await s.opening()).items).toEqual([]);
  s.heard('Check the release.');
  await s.call('delegate', {});
  expect(s.posts).toEqual([{ url: '/api/v2/threads/mine/messages', body: { text: 'Check the release.' } }]);
  s.controller.abort();
});
