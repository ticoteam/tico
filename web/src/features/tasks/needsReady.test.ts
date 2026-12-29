import { QueryClient } from '@tanstack/react-query';
import { expect, it, vi } from 'vitest';
import { needsReady } from './needs';
import { flowCountStatusQuery, flowQuery } from './queries';

it('waits for what waits on the person, once, and not at all while its list is held', async () => {
  const qc = new QueryClient();
  const read = vi.spyOn(qc, 'ensureQueryData').mockResolvedValue({ count: 1, wakeAt: null, taskIds: ['t1'] } as never);
  await needsReady(qc);
  expect(read).toHaveBeenCalledExactlyOnceWith(flowCountStatusQuery);
  qc.setQueryData(flowQuery.queryKey, { items: [], count: 0 } as never);
  await needsReady(qc);
  expect(read).toHaveBeenCalledTimes(1);
});
