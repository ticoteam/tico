import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { archive, restore } from './act';
import type { AsstThread } from './model';
import { openNow, setOpenNow } from './state';

// An archive that answers after the person moved to another thread leaves them there; Main takes the archived
// thread's place only while it is still what shows.

let answer: ((error?: Error) => void)[] = [];
const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));
vi.mock('./queries', () => ({ archiveThread: () => new Promise<void>((done, fail) => answer.push((error) => error ? fail(error) : done())) }));
vi.mock('@/kit/Toast', () => ({ toast }));

const X: AsstThread = { id: 'x', title: 'Flights' };

beforeEach(() => {
  answer = [];
  toast.mockClear();
});
afterEach(() => setOpenNow(null));

it('moved on meanwhile: the other thread stays', async () => {
  setOpenNow('x');
  const done = archive(X);
  setOpenNow('y');
  answer[0]!();
  await done;
  expect(openNow()).toBe('y');
});

it('lets the phone picker decide whether to open a restored thread after a delayed reply', async () => {
  const pick = vi.fn();
  const done = restore(X, pick);
  setOpenNow('y');
  answer[0]!();
  expect(await done).toBe(true);
  expect(pick).toHaveBeenCalledWith('x');
  expect(openNow()).toBe('y');
});

it('still on it: Main shows in its place', async () => {
  setOpenNow('x');
  const done = archive(X);
  answer[0]!();
  await done;
  expect(openNow()).toBe(null);
});

it.each([
  [archive, "Couldn't archive"],
  [restore, "Couldn't bring back"],
] as const)('shows the server’s reason when a thread action is refused', async (action, text) => {
  const request = action(X);
  answer[0]!(new ApiError(403, 'forbidden', 'Only the thread owner can do this.'));
  await request;
  expect(toast).toHaveBeenCalledWith({ text, name: 'Only the thread owner can do this.', kind: 'failed' });
});
