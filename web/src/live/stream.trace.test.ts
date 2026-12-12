import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type * as client from '@/api/client';
import { ApiError } from '@/api/client';
import { queryClient } from '@/data/query-client';
import { FakeEventSource, opening, task, taskFrame } from './fake-stream';
import { liveStatus, restartLive, startLive, stopLive } from './stream';

// The live stream's connection loop, driven through the steps formal/LiveStream.tla names, with one observation per
// step in the model's words. With VITE_LIVE_STREAM_TRACE=1 each observation is printed as one
// `LIVE_STREAM_TRACE <run> {json}` line; scripts/check_formal.py collects each run as JSON Lines and checks it against
// the model (`everystate conform`): the model and this file change together, or the check fails.
//
// What is observed is what the code really did: liveStatus(), whether an EventSource is open, the timers stream.ts
// left pending (setTimeout is replaced by a list this file fires by hand, so each step fires exactly one timer), and
// the `/api/v2/me` probes still waiting for an answer. `started` and `handle` are not visible from outside the module
// and are left to the model. A step the model has no action for (a topic event, restartLive(), an event from a
// stream that was replaced) is not logged: the test checks that it changed nothing the model sees.

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('@/api/client', async (importOriginal) => {
  const real = await importOriginal<typeof client>();
  return { ...real, api: { ...real.api, get: (...a: unknown[]) => mocks.get(...a) } };
});

// fake-stream's EventSource reopens on any fed event; the model's `es` is the one stream.ts has not closed.
class TracedEventSource extends FakeEventSource {
  closed = false;
  override close(): void {
    this.closed = true;
    super.close();
  }
}

const RETRY_FN = 'connect'; // stream.ts: retryTimer and restartTimer both call connect()
const HIDDEN_FN = 'suspend'; // stream.ts: the iPhone app's hidden-page timer
const RESTART_MS = 30; // stream.ts RESTART_MS
const OFFLINE_AFTER_MS = 10_000; // stream.ts OFFLINE_AFTER_MS

interface Timer {
  id: number;
  fn: () => void;
  name: string;
  ms: number;
}
const timers = new Map<number, Timer>();
let nextId = 1;
const realSetTimeout = globalThis.setTimeout;

const kind = (t: Timer) =>
  t.name === RETRY_FN
    ? t.ms === RESTART_MS
      ? 'restart'
      : 'retry'
    : t.name === HIDDEN_FN
      ? 'hidden'
      : t.ms === OFFLINE_AFTER_MS
        ? 'offline'
        : 'other';
const pending = (k: string) => [...timers.values()].filter((t) => kind(t) === k);

function fire(k: 'retry' | 'restart' | 'offline' | 'hidden'): void {
  const all = pending(k);
  // Each pending timer of a kind is a separate step in the model: the one stream.ts set last is the one its handle names.
  const t = all.at(-1);
  if (!t) throw new Error(`no ${k} timer is pending`);
  timers.delete(t.id);
  t.fn();
}

// A probe is `api.get('/api/v2/me')`. One the run holds is answered later by hand (`expired`'s probe(true), the
// model's ProbeIn and ProbeOut); the rest (a resumed stream's `ready`, a second failure in a row) answer at once as the
// same person, which the model does not see.
const ME = { actor: 'human:a', email: '', role: 'human' };
let holdNext = false;
const held: { ok: (v: unknown) => void; fail: (e: unknown) => void }[] = [];

async function settled(): Promise<void> {
  // A probe's answer runs through a few awaits; a macrotask on the real clock lets every one of them finish.
  for (let i = 0; i < 3; i++) await new Promise((r) => realSetTimeout(r, 0));
}

function recorder(run: string) {
  const lines: object[] = [];
  const snapshot = () => ({
    status: liveStatus() === 'signed-out' ? 'signedout' : liveStatus(),
    es: FakeEventSource.all.some((s) => !(s as TracedEventSource).closed),
    timers: pending('retry').length,
    probes: held.length,
    offlineTimer: pending('offline').length > 0,
  });
  return {
    lines,
    snapshot,
    observe(action: string | null): void {
      const state = snapshot();
      expect(pending('offline').length).toBeLessThanOrEqual(1);
      lines.push({ ...(action && { action }), state });
    },
    /** A step the model does not see: nothing it observes may change. */
    unseen(): void {
      const last = lines.at(-1) as { state: object };
      expect(snapshot()).toEqual(last.state);
    },
    print(): void {
      if (import.meta.env.VITE_LIVE_STREAM_TRACE === '1')
        for (const line of lines) console.info(`LIVE_STREAM_TRACE ${run} ${JSON.stringify(line)}`);
    },
  };
}

const current = () => FakeEventSource.last;
const expired = (s = current()) => {
  holdNext = true;
  s.feed('event: expired\ndata: {}\n\n');
  expect(holdNext).toBe(false);
};
const answer = async (how: 'same' | '401') => {
  const p = held.shift();
  if (!p) throw new Error('no probe is waiting');
  if (how === 'same') p.ok(ME);
  else p.fail(new ApiError(401, 'unauthenticated', 'Sign in again'));
  await settled();
};

beforeEach(() => {
  timers.clear();
  held.length = 0;
  holdNext = false;
  FakeEventSource.all = [];
  vi.stubGlobal('EventSource', TracedEventSource);
  vi.stubGlobal('setTimeout', (fn: (...a: unknown[]) => void, ms = 0, ...args: unknown[]) => {
    const id = nextId++;
    timers.set(id, { id, fn: () => fn(...args), name: fn.name, ms });
    return id;
  });
  vi.stubGlobal('clearTimeout', (id: number | undefined) => void (id !== undefined && timers.delete(id)));
  mocks.get.mockImplementation(() => {
    if (!holdNext) return Promise.resolve(ME);
    holdNext = false;
    return new Promise((ok, fail) => held.push({ ok, fail }));
  });
});

afterEach(() => {
  stopLive();
  queryClient.clear();
  vi.unstubAllGlobals();
  delete (window as { tico?: unknown }).tico;
  Reflect.deleteProperty(document, 'visibilityState');
});

/** The page in the iPhone app, hidden and shown as the app's warm pool does. */
function iPhonePage() {
  let visibility: DocumentVisibilityState = 'visible';
  (window as { tico?: unknown }).tico = { platform: 'ios' };
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
  const to = (state: DocumentVisibilityState) => {
    visibility = state;
    document.dispatchEvent(new Event('visibilitychange'));
  };
  return { hide: () => to('hidden'), show: () => to('visible') };
}

it('records the stream through connect, events, failures with backoff, offline, expiry and stop', async () => {
  const t = recorder('lifecycle');
  t.observe(null);
  startLive();
  t.observe('StartLive');
  current().feed(opening(900));
  t.observe('Ready');
  expect(liveStatus()).toBe('live');
  current().feed(taskFrame(901, task('t1')));
  t.unseen();

  current().fail();
  t.observe('Error');
  const firstRetry = pending('retry').map((x) => x.ms);
  expect(firstRetry).toHaveLength(1);
  expect(firstRetry[0]).toBeGreaterThanOrEqual(250);
  expect(firstRetry[0]).toBeLessThanOrEqual(1_750);
  fire('retry');
  t.observe('RetryFire');
  current().feed(opening(905, 901));
  await settled(); // a resumed stream asks who is signed in before it is live
  t.observe('Ready');
  expect(liveStatus()).toBe('live');

  // Failing again backs off; the offline timer counts from the first failure, so a retry does not push it back.
  current().fail();
  t.observe('Error');
  fire('retry');
  t.observe('RetryFire');
  current().fail();
  await settled();
  t.observe('Error');
  expect(pending('retry')[0]?.ms).toBeGreaterThanOrEqual(800);
  fire('offline');
  t.observe('OfflineFire');
  expect(liveStatus()).toBe('offline');
  fire('retry');
  t.observe('RetryFire');
  current().feed(opening(910, 905));
  await settled();
  t.observe('Ready');

  // The server ends the session: still the same person, so it reconnects after a pause.
  expired();
  t.observe('Expired');
  await answer('same');
  t.observe('ProbeIn');
  fire('retry');
  t.observe('RetryFire');
  current().feed(opening(915, 910));
  await settled();
  t.observe('Ready');

  // The iPhone app hides the page: after a minute its stream closes, still live, and a change of follows waits. Shown
  // again, it opens from where it was; its ready finds it live already, so nothing the model sees changes.
  const from = current().params.get('after');
  const page = iPhonePage();
  page.hide();
  t.unseen();
  fire('hidden');
  t.observe('Suspend');
  expect(liveStatus()).toBe('live');
  restartLive();
  t.unseen();
  page.show();
  t.observe('Wake');
  expect(current().params.get('after')).toBe(from);
  current().feed(opening(920, 915));
  await settled();
  t.unseen();

  stopLive();
  t.observe('StopLive');
  expect(timers.size).toBe(0);
  t.print();
  expect(t.lines).toHaveLength(19);
});

// The schedules the model's counterexamples took (formal/LiveStream.broken.cfg): a stop while a retry and a restart
// are pending, two connects overlapping, an expired probe answering after a wake and a failure (the orphaned retry
// timer), and a sign-out with a second probe still out. Nothing is asserted about the timers in the middle:
// scripts/check_formal.py compares the run with the model.
it('records the stream through stops, overlapping connects, late probes and a sign-out', async () => {
  const t = recorder('races');
  t.observe(null);
  startLive();
  t.observe('StartLive');
  current().feed(opening(900));
  t.observe('Ready');

  // A stop while a retry is pending, and again while a restart is pending: nothing is left to fire.
  current().fail();
  t.observe('Error');
  stopLive();
  t.observe('StopLive');
  startLive();
  t.observe('StartLive');
  current().feed(opening(900));
  t.observe('Ready');
  restartLive();
  expect(pending('restart')).toHaveLength(1);
  t.unseen();
  stopLive();
  t.observe('StopLive');
  expect(pending('restart')).toHaveLength(0);

  // Two connects overlapping: the first stream's late events are its own and change nothing.
  startLive();
  t.observe('StartLive');
  const first = current();
  window.dispatchEvent(new Event('online'));
  t.observe('Wake');
  first.feed(opening(900));
  first.fail();
  t.unseen();
  current().feed(opening(900));
  t.observe('Ready');

  // The restart timer fires after the stream failed: its connect() is the model's Wake, and clears the retry.
  restartLive();
  t.unseen();
  current().fail();
  t.observe('Error');
  fire('restart');
  t.observe('Wake');
  current().feed(opening(905, 900));
  await settled();
  t.observe('Ready');

  // expired's probe answers after a wake and a failure: one retry timer, not two.
  expired();
  t.observe('Expired');
  window.dispatchEvent(new Event('online'));
  t.observe('Wake');
  current().fail();
  t.observe('Error');
  await answer('same');
  t.observe('ProbeIn');
  fire('retry');
  t.observe('RetryFire');

  // Two probes out, a failure, then a 401: signed out and quiet, and the late second answer arms nothing.
  expired();
  t.observe('Expired');
  window.dispatchEvent(new Event('online'));
  t.observe('Wake');
  expired();
  t.observe('Expired');
  window.dispatchEvent(new Event('online'));
  t.observe('Wake');
  current().fail();
  t.observe('Error');
  await answer('401');
  t.observe('ProbeOut');
  expect(liveStatus()).toBe('signed-out');
  window.dispatchEvent(new Event('online'));
  t.unseen();
  await answer('same');
  t.observe('ProbeIn');

  // Back after the sign-out: the stream opens again with its offline timer.
  startLive();
  t.observe('StartLive');
  stopLive();
  t.observe('StopLive');
  t.print();
  expect(t.lines).toHaveLength(28);
});
