import { afterEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient } from '@/data';
import { giveTask, moveTask } from './queries';

afterEach(() => {
  vi.unstubAllGlobals();
  queryClient.clear();
});

describe('a change a company rule holds', () => {
  it.each([
    ['a close', () => moveTask('t1', 'closed')],
    ['a new owner', () => giveTask('t1', 'human:dana')],
  ])('%s is refused with the reason, and the task shows as it was', async (_what, change) => {
    const task = { id: 't1', status: 'open', owner_id: 'human:me' };
    queryClient.setQueryData(keys.tasks.detail('t1'), task);
    vi.stubGlobal('fetch', async () => Response.json({ held: { text: 'Ask Legal first' } }));
    await expect(change()).rejects.toMatchObject({ code: 'held', message: 'Ask Legal first' });
    expect(queryClient.getQueryData(keys.tasks.detail('t1'))).toEqual(task);
  });
});
