import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/api/client';
import { queryClient } from '@/data';
import { connectionChanged } from '@/data/held';
import type { TicoDesktop } from '@/desktop';
import { installNotices, noticesSettled, resetNotices } from './notices';
import { dispatch, resetPatchState } from './patch';

// System notifications (platforms.md 4.7): a new ask and a ring, only while the page is out of sight, once each.
// No real Notification: a stand-in records what would show.

const { go } = vi.hoisted(() => ({ go: vi.fn(async (_id: string, _input: unknown) => ({ ok: true })) }));
vi.mock('@/actions', () => ({ run: go }));
const push = vi.hoisted(() => ({ on: false, cleared: vi.fn(async (_tag: string) => undefined) }));
vi.mock('@/data/push', () => ({ canPush: () => false, takePush: async () => undefined, endPush: async () => undefined, pushed: () => push.on, clearPushed: push.cleared }));

class FakeNote {
  static permission: NotificationPermission = 'granted';
  static shown: FakeNote[] = [];
  onclick: (() => void) | null = null;
  close = vi.fn();
  constructor(
    public title: string,
    public opts: NotificationOptions,
  ) {
    FakeNote.shown.push(this);
  }
}

let hidden = true;
const ask = (id: string, more: Record<string, unknown> = {}) => ({ id, kind: 'ask', line: `Approve the plan ${id}`, since: null, task: { id: `t-${id}`, number: 12 }, ...more });
let list: ReturnType<typeof ask>[] = [];
const titles = () => FakeNote.shown.map((n) => n.title);

async function needs(...changed: string[]) {
  dispatch('needs', [{ changed }]);
  await noticesSettled();
}

beforeAll(() => installNotices());

beforeEach(() => {
  FakeNote.shown = [];
  FakeNote.permission = 'granted';
  hidden = true;
  list = [];
  vi.stubGlobal('Notification', FakeNote);
  vi.spyOn(window, 'focus').mockImplementation(() => undefined);
  vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  vi.spyOn(document, 'hasFocus').mockImplementation(() => !hidden);
  vi.spyOn(api, 'get').mockImplementation(async (path: string) => {
    const ids = new URL(path, 'http://x').searchParams.get('ids');
    return { actor: 'human:p1', items: ids ? list.filter((it) => ids.split(',').includes(it.id)) : list } as never;
  });
  queryClient.setQueryData(['me'], { id: 'human:p1', email: 'p1@example.com' });
  queryClient.setQueryData(['settings', 'humans'], [{ id: 'p1', notify_browser: true }]);
  queryClient.setQueryData(['directory'], { actors: [], byId: { 'human:ann': { id: 'human:ann', name: 'Ann' } } });
});

afterEach(() => {
  resetNotices();
  queryClient.clear();
  localStorage.clear();
  delete (window as { tico?: TicoDesktop }).tico;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  go.mockReset();
});

describe('asks', () => {
  it('notifies a new ask once, never what already waited', async () => {
    list = [ask('old'), ask('a1')];
    await needs('a1');
    expect(titles()).toEqual(['Waiting on you']);
    expect(FakeNote.shown[0]!.opts).toMatchObject({ body: 'Approve the plan a1', tag: 'need-a1' });
    // both change again later: neither is new
    await needs('old', 'a1');
    expect(FakeNote.shown).toHaveLength(1);
  });

  it('seeds from Flow\'s list this tab holds, even an empty one, with no list read of its own', async () => {
    const reads = () => vi.mocked(api.get).mock.calls.map(([p]) => String(p)).filter((p) => p.includes('limit='));
    list = [ask('old'), ask('a1')];
    queryClient.setQueryData(['flow'], { count: 1, items: [], requests: [], itemIds: ['old'] });
    await needs('a1');
    expect(titles()).toEqual(['Waiting on you']);
    // what already waited stays quiet when it moves
    await needs('old');
    expect(titles()).toEqual(['Waiting on you']);
    expect(reads()).toEqual([]);
    // read and empty: nothing waited, still no read
    resetNotices();
    localStorage.clear();
    queryClient.setQueryData(['flow'], { count: 0, items: [], requests: [], itemIds: [] });
    list = [ask('b1')];
    await needs('b1');
    expect(titles()).toEqual(['Waiting on you', 'Waiting on you']);
    expect(reads()).toEqual([]);
  });

  it('reads no list while another tab\'s seed is fresh; seeds again once it is old', async () => {
    const reads = () => vi.mocked(api.get).mock.calls.map(([p]) => String(p)).filter((p) => p.includes('limit='));
    list = [ask('a1')];
    localStorage.setItem('tico.notified.seed.p1', String(Date.now() - 60_000));
    await needs('a1');
    expect(titles()).toEqual(['Waiting on you']);
    expect(reads()).toEqual([]);
    resetNotices();
    localStorage.setItem('tico.notified.seed.p1', String(Date.now() - 31 * 60_000));
    list = [ask('a2')];
    await needs('a2');
    expect(reads()).toHaveLength(1);
    // this tab's own seed is now the fresh one
    expect(Number(localStorage.getItem('tico.notified.seed.p1'))).toBeGreaterThan(Date.now() - 60_000);
  });

  it('drops a batch that was queued before sign-out, so it never notifies after it', async () => {
    list = [ask('a1'), ask('b1')];
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    const get = vi.mocked(api.get).getMockImplementation()!;
    vi.mocked(api.get).mockImplementation(async (path) => {
      await gate;
      return get(path);
    });
    dispatch('needs', [{ changed: ['a1'] }]);
    dispatch('needs', [{ changed: ['b1'] }]);
    const before = noticesSettled();
    connectionChanged('signed-out');
    release();
    await before;
    expect(FakeNote.shown).toHaveLength(0);
  });

  it('stays quiet while the page is in front, and that item never notifies later', async () => {
    hidden = false;
    list = [ask('a1')];
    await needs('a1');
    hidden = true;
    await needs('a1');
    expect(FakeNote.shown).toHaveLength(0);
  });

  it('not for the person’s own ask, an @, or with the switch off', async () => {
    list = [ask('mine', { ask: { asked_by: 'human:p1' } }), ask('at', { kind: 'mention' })];
    await needs('mine', 'at');
    expect(FakeNote.shown).toHaveLength(0);

    queryClient.setQueryData(['settings', 'humans'], [{ id: 'p1', notify_browser: false }]);
    list = [ask('a2')];
    await needs('a2');
    expect(FakeNote.shown).toHaveLength(0);
  });

  it('a click opens the task', async () => {
    list = [ask('a1')];
    await needs('a1');
    FakeNote.shown[0]!.onclick!();
    await vi.waitFor(() => expect(go).toHaveBeenCalledWith('shell.goTo', { to: '/task/12' }, { via: 'click' }));
  });

  it('continues persisting remembered ids after localStorage reaches the 200-item cap', async () => {
    const existing = Array.from({ length: 200 }, (_, i) => `old-${i}`);
    localStorage.setItem('tico.notified.p1', JSON.stringify(existing));
    list = [ask('new-201')];
    await needs('new-201');
    expect(FakeNote.shown).toHaveLength(1);
    const stored = JSON.parse(localStorage.getItem('tico.notified.p1') || '[]') as string[];
    expect(stored).toHaveLength(200);
    expect(stored).toContain('new-201');
    expect(stored).not.toContain('old-0');

    // Receiving the same 201st ask again must not duplicate-notify
    await needs('new-201');
    expect(FakeNote.shown).toHaveLength(1);
  });

  it('guards /needs-you?ids= with navigator.locks so concurrent hidden tabs fetch once per event', async () => {
    // Pre-seed so the event takes the /needs-you?ids= path (not the initial limit=200 seed).
    localStorage.setItem('tico.notified.seed.p1', String(Date.now()));
    let tail = Promise.resolve();
    const request = vi.fn(<T,>(_name: string, fn: () => Promise<T>): Promise<T> => {
      const next = tail.then(fn, fn);
      tail = next.then(
        () => undefined,
        () => undefined,
      );
      return next;
    });
    Object.defineProperty(navigator, 'locks', { configurable: true, value: { request } });
    try {
      list = [ask('x1')];
      // Simulate two hidden tabs receiving the exact same needs version.
      dispatch('needs', [{ changed: ['x1'], version: 'v99' }]);
      await noticesSettled();
      resetNotices();
      dispatch('needs', [{ changed: ['x1'], version: 'v99' }]);
      await noticesSettled();
      const idReads = vi.mocked(api.get).mock.calls.filter(([p]) => String(p).includes('/api/v2/needs-you?ids='));
      expect(request).toHaveBeenCalled();
      expect(idReads).toHaveLength(1);
      expect(FakeNote.shown).toHaveLength(1);
    } finally {
      Reflect.deleteProperty(navigator, 'locks');
    }
  });
});

describe('rings', () => {
  const call = (id: string, connector = 'human:ann') => ({ id, connector, ring: true, state: 'live', title: 'Weekly plan' });

  it('leaves a ring to the push in a browser that takes one, and takes that away when the ring stops', async () => {
    push.on = true;
    try {
      queryClient.setQueryData(['calls', 'ringing'], { calls: [call('c9')] });
      await Promise.resolve();
      queryClient.setQueryData(['calls', 'ringing'], { calls: [] });
      expect(push.cleared).toHaveBeenCalledWith('call-c9');
      expect(FakeNote.shown).toHaveLength(0);
    } finally {
      push.on = false;
    }
  });

  it('notifies a call ringing the person, and takes it away when the ring stops', async () => {
    queryClient.setQueryData(['calls', 'ringing'], { calls: [call('c1'), call('c2', 'human:p1')] });
    await vi.waitFor(() => expect(titles()).toEqual(['Ann']));
    expect(FakeNote.shown[0]!.opts).toMatchObject({ body: 'Weekly plan', tag: 'call-c1' });
    queryClient.setQueryData(['calls', 'ringing'], { calls: [call('c1')] });
    expect(FakeNote.shown).toHaveLength(1);
    queryClient.setQueryData(['calls', 'ringing'], { calls: [] });
    expect(FakeNote.shown[0]!.close).toHaveBeenCalled();
  });

  it('never shows a call ring when sign-out lands while the desktop app is asked which company this is', async () => {
    let answer!: (v: unknown[]) => void;
    (window as { tico?: TicoDesktop }).tico = {
      companies: { list: () => new Promise((r) => (answer = r)), switchTo: async () => undefined },
    } as unknown as TicoDesktop;
    queryClient.setQueryData(['calls', 'ringing'], { calls: [call('c1')] });
    await vi.waitFor(() => expect(answer).toBeTypeOf('function'));
    connectionChanged('signed-out');
    answer([{ id: 'co1', name: 'Fernhill', self: true }]);
    await new Promise((r) => setTimeout(r, 0));
    expect(FakeNote.shown).toHaveLength(0);
  });

  it('a ring lookup from before sign-out does not take over the newer ring notice, so it closes when the ring stops', async () => {
    const answers: ((v: unknown[]) => void)[] = [];
    (window as { tico?: TicoDesktop }).tico = {
      companies: { list: () => new Promise((r) => answers.push(r)), switchTo: async () => undefined },
    } as unknown as TicoDesktop;
    queryClient.setQueryData(['calls', 'ringing'], { calls: [call('c1')] });
    await vi.waitFor(() => expect(answers).toHaveLength(1));
    connectionChanged('signed-out');
    // Still ringing after the reset: a new notice starts under the new generation.
    queryClient.setQueryData(['calls', 'ringing'], { calls: [{ ...call('c1') }] });
    await vi.waitFor(() => expect(answers).toHaveLength(2));
    answers[1]!([]);
    await vi.waitFor(() => expect(FakeNote.shown).toHaveLength(1));
    answers[0]!([]);
    await new Promise((r) => setTimeout(r, 0));
    queryClient.setQueryData(['calls', 'ringing'], { calls: [] });
    expect(FakeNote.shown[0]!.close).toHaveBeenCalled();
  });

  it('closes open call-ring notifications on signed-out and stopLive / resetPatchState', async () => {
    queryClient.setQueryData(['calls', 'ringing'], { calls: [call('c1')] });
    await vi.waitFor(() => expect(FakeNote.shown).toHaveLength(1));
    connectionChanged('signed-out');
    expect(FakeNote.shown[0]!.close).toHaveBeenCalledTimes(1);

    queryClient.setQueryData(['calls', 'ringing'], { calls: [call('c2')] });
    await vi.waitFor(() => expect(FakeNote.shown).toHaveLength(2));
    resetPatchState();
    expect(FakeNote.shown[1]!.close).toHaveBeenCalledTimes(1);
  });

  it('nothing without permission', async () => {
    FakeNote.permission = 'default';
    queryClient.setQueryData(['calls', 'ringing'], { calls: [call('c1')] });
    await Promise.resolve();
    expect(FakeNote.shown).toHaveLength(0);
  });
});

describe('in the desktop app', () => {
  it('puts the company first with two companies, and a click brings that company forward, then opens the address', async () => {
    const order: string[] = [];
    (window as { tico?: TicoDesktop }).tico = {
      companies: {
        list: async () => [
          { id: 'co1', name: 'Fernhill', self: true },
          { id: 'co2', name: 'Other', self: false },
        ],
        switchTo: async (id: string) => void order.push(`switch ${id}`),
      },
    } as unknown as TicoDesktop;
    go.mockImplementation(async (_id: string, input: unknown) => {
      order.push(`go ${(input as { to: string }).to}`);
      return { ok: true };
    });
    list = [ask('a1')];
    await needs('a1');
    expect(titles()).toEqual(['Fernhill · Waiting on you']);
    FakeNote.shown[0]!.onclick!();
    await vi.waitFor(() => expect(order).toEqual(['switch co1', 'go /task/12']));
  });

  it('shows nothing when sign-out lands while the desktop app is asked which company this is', async () => {
    let answer!: (v: unknown[]) => void;
    (window as { tico?: TicoDesktop }).tico = {
      companies: { list: () => new Promise((r) => (answer = r)), switchTo: async () => undefined },
    } as unknown as TicoDesktop;
    list = [ask('a1')];
    dispatch('needs', [{ changed: ['a1'] }]);
    const before = noticesSettled();
    await vi.waitFor(() => expect(answer).toBeTypeOf('function'));
    connectionChanged('signed-out');
    answer([{ id: 'co1', name: 'Fernhill', self: true }]);
    await before;
    expect(FakeNote.shown).toHaveLength(0);
  });

  it('one company: the title alone', async () => {
    (window as { tico?: TicoDesktop }).tico = {
      companies: { list: async () => [{ id: 'co1', name: 'Fernhill', self: true }], switchTo: async () => undefined },
    } as unknown as TicoDesktop;
    list = [ask('a1')];
    await needs('a1');
    expect(titles()).toEqual(['Waiting on you']);
  });
});
