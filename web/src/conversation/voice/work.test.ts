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
  s.audioStart();
  s.audioStop();
  s.heard('Yes,');
  s.heard('please!');
  await s.call('decide', {});
  await s.call('decide', {});
  expect(s.posts).toEqual([{ url: '/api/v2/access-requests/a/grant', body: { level: 'read' } }]);
  s.controller.abort();
});

it('never accepts injected items, a qualified yes or a decision after hangup', async () => {
  const s = session();
  await s.opening();
  await expect(s.call('focus', { ids: ['other'] })).rejects.toThrow();
  await s.call('focus', { ids: ['access:a'] });
  s.audioStart();
  s.audioStop();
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

it('keeps a paused instruction intact across noise and unavailable queue tools in a DM', async () => {
  const s = session(false);
  s.heard('Check the schedule');
  s.heard('   ');
  s.heard('for next Tuesday.');
  expect(await s.call('get_queue', {})).toHaveProperty('error');
  await s.call('delegate', {});
  expect(s.posts).toEqual([{ url: '/api/v2/threads/mine/messages', body: { text: 'Check the schedule for next Tuesday.' } }]);
  s.controller.abort();
});

it('forwards progress and the final reply once each without treating either as a spoken confirmation', async () => {
  const s = session();
  await s.opening();
  s.heard('Check my calendar.');
  await s.call('delegate', {});
  for (const id of ['progress', 'progress', 'final']) {
    dispatch('messages', [{ thread_id: 'mine', message: { id, sender_id: to.agent, body: id } }]);
  }
  expect(s.update).toHaveBeenCalledTimes(2);
  expect(s.update).toHaveBeenLastCalledWith(expect.stringContaining('final'));
  s.controller.abort();
});

it('keeps a protected proposal out of spoken decisions even before read-back', async () => {
  const s = session();
  const fetcher = vi.fn(async (url: string) => {
    if (url.includes('/needs-you'))
      return Response.json({ items: [{ id: 'one', kind: 'tico_ok', line: 'Change account', tico_ok: { id: 'a', summary: 'Change account' } }] });
    return Response.json({ action: { id: 'a', summary: 'Change account', method: 'POST', path: '/api/v2/tokens', status: 'pending' } });
  });
  vi.stubGlobal('fetch', fetcher);
  await s.opening();
  expect(await s.call('focus', { ids: ['one'] })).toHaveProperty('error');
  s.heard('Yes');
  expect(await s.call('decide', {})).toHaveProperty('error');
  expect(fetcher).toHaveBeenCalledTimes(2);
  s.controller.abort();
});

it('never allows an older proposal lookup to replace the latest spoken selection', async () => {
  const s = session();
  let release!: (value: Response) => void;
  const pending = new Promise<Response>((resolve) => { release = resolve; });
  const item = { id: 'one', kind: 'tico_ok', line: 'Post update', tico_ok: { id: 'a', summary: 'Post update' } };
  const original = fetch;
  vi.stubGlobal('fetch', (url: string, init: RequestInit) => {
    if (url.includes('/needs-you')) return Response.json({ items: [...s.items, item] });
    if (url.endsWith('/actions/a')) return pending;
    return original(url, init);
  });
  await s.opening();
  const older = s.call('focus', { ids: ['one'] });
  await s.call('focus', { ids: ['access:a'] });
  s.audioStart();
  s.audioStop();
  release(Response.json({ action: { id: 'a', method: 'POST', path: '/api/v2/messages', status: 'pending', summary: item.line } }));
  expect(await older).toHaveProperty('error');
  s.heard('Yes');
  await s.call('decide', {});
  expect(s.posts.map((p) => p.url)).toEqual(['/api/v2/access-requests/a/grant']);
  s.controller.abort();
});

it('requires an uninterrupted read-back for the current decision', async () => {
  const s = session();
  await s.opening();
  for (const interruption of ['no audio', 'cut short', 'changed']) {
    await s.call('focus', { ids: ['access:a'] });
    if (interruption !== 'no audio') s.audioStart();
    if (interruption === 'cut short') s.interrupt();
    if (interruption === 'changed') await s.call('focus', { ids: ['access:b'] });
    s.audioStop();
    s.heard('Yes');
    expect(await s.call('decide', {})).toHaveProperty('error');
  }
  expect(s.posts).toEqual([]);
  s.controller.abort();
});
