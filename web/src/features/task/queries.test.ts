import { afterEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient } from '@/data';
import { moveTask } from './queries';

afterEach(() => {
  vi.unstubAllGlobals();
  queryClient.clear();
});

describe('a change a company rule holds', () => {
  it('is refused with the reason, and the task shows as it was', async () => {
    const task = { id: 't1', status: 'open', owner_id: 'human:me' };
    queryClient.setQueryData(keys.tasks.detail('t1'), task);
    vi.stubGlobal('fetch', async () => Response.json({ held: { text: 'Ask Legal first' } }));
    await expect(moveTask('t1', 'closed')).rejects.toMatchObject({ code: 'held', message: 'Ask Legal first' });
    expect(queryClient.getQueryData(keys.tasks.detail('t1'))).toEqual(task);
  });
});
