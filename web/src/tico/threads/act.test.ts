import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { archive } from './act';
import type { AsstThread } from './model';
import { openNow, setOpenNow } from './state';

// An archive that answers after the person moved to another thread leaves them there; Main takes the archived
// thread's place only while it is still what shows.

let answer: (() => void)[] = [];
vi.mock('./queries', () => ({ archiveThread: () => new Promise<void>((done) => answer.push(done)) }));
vi.mock('@/kit/Toast', () => ({ toast: () => {} }));

const X: AsstThread = { id: 'x', title: 'Flights' };

beforeEach(() => {
  answer = [];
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

it('still on it: Main shows in its place', async () => {
  setOpenNow('x');
  const done = archive(X);
  answer[0]!();
  await done;
  expect(openNow()).toBe(null);
});
