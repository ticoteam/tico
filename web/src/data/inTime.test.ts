import { QueryClient } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { firstRead, inTime } from './inTime';

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

const settled = async (wait: Promise<unknown>) => {
  let done = false;
  void wait.then(() => (done = true));
  await vi.advanceTimersByTimeAsync(0);
  return () => done;
};

it('waits for the read, and goes on as soon as it lands or is refused', async () => {
  let land = () => {};
  const done = await settled(inTime(new Promise<void>((go) => (land = go))));
  expect(done()).toBe(false);
  land();
  await vi.advanceTimersByTimeAsync(0);
  expect(done()).toBe(true);
  expect((await settled(inTime(Promise.reject(new Error('no')))))()).toBe(true);
});

it('opens the page without a read that takes longer than a moment', async () => {
  const done = await settled(inTime(new Promise(() => {}), 600));
  await vi.advanceTimersByTimeAsync(599);
  expect(done()).toBe(false);
  await vi.advanceTimersByTimeAsync(1);
  expect(done()).toBe(true);
});

it('waits for a first read only: one already answered is read again behind the page', async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 1000 } } });
  const read = vi.fn((): Promise<string> => new Promise(() => {}));
  const query = { queryKey: ['tabs'], queryFn: read };
  expect((await settled(firstRead(qc, query)))()).toBe(false);
  await qc.cancelQueries();
  qc.setQueryData(['tabs'], 'held');
  await vi.advanceTimersByTimeAsync(1001);
  expect((await settled(firstRead(qc, query)))()).toBe(true);
  expect(read).toHaveBeenCalledTimes(2);
  qc.clear();
});

it('never waits again for a read that was refused', async () => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const query = { queryKey: ['no'], queryFn: vi.fn(() => Promise.reject(new Error('no'))) };
  await firstRead(qc, query);
  query.queryFn.mockReturnValue(new Promise<never>(() => {}));
  expect((await settled(firstRead(qc, query)))()).toBe(true);
  qc.clear();
});
