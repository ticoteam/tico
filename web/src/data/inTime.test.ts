import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { inTime } from './inTime';

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

const settled = async (wait: Promise<void>) => {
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
