import { QueryObserver } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { clearHeld, connectionChanged, heldCount, sessionEpoch, shouldHold } from './held';
import { takeOwed } from './onScreen';
import { cancelQuietRefetch, NeedsConnection, QUIET_STALE_MS, quietRoot, refetchQuiet, write } from './optimistic';
import { queryClient } from './query-client';

afterEach(() => {
  cancelQuietRefetch();
  takeOwed();
  clearHeld();
  queryClient.clear();
});

interface Row {
  id: string;
  title: string;
}
interface List {
  tasks: Row[];
}
const key = ['tasks', 'list', { status: 'open' }];
const rename = (title: string) => (d: List) => ({ ...d, tasks: d.tasks.map((t) => ({ ...t, title })) });
const titles = () => queryClient.getQueryData<List>(key)?.tasks.map((t) => t.title);

describe('write', () => {
  it('shows the change at once and puts the row back when the server refuses it', async () => {
    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
    const refused = new ApiError(422, 'validation', 'Title is required');
    const sent = write({ key, optimistic: rename(''), send: () => Promise.reject(refused) });
    expect(titles()).toEqual(['']);
    await expect(sent).rejects.toBe(refused);
    expect(titles()).toEqual(['Plan']);
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(false); // put back, not read again
  });

  it('leaves nothing made up when the key had not been read before the refused change', async () => {
    const runs = ['maintenance', 'runs'];
    const sent = write({ key: runs, optimistic: (cur: unknown[] | undefined) => [{ id: 'tmp:1' }, ...(cur ?? [])], send: () => Promise.reject(new ApiError(403, 'forbidden', 'No')) });
    expect(queryClient.getQueryData(runs)).toEqual([{ id: 'tmp:1' }]);
    await expect(sent).rejects.toBeInstanceOf(ApiError);
    expect(queryClient.getQueryData(runs)).toBeUndefined();
  });

  it('reads the key again when the stream changed it meanwhile, rather than putting back a stale copy', async () => {
    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
    let fail!: (e: unknown) => void;
    const sent = write({ key, optimistic: rename('Mine'), send: () => new Promise((_, rej) => (fail = rej)) });
    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Theirs' }] });
    fail(new ApiError(409, 'task_changed', 'Changed'));
    await expect(sent).rejects.toBeInstanceOf(ApiError);
    expect(titles()).toEqual(['Theirs']);
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
  });

  it('with wait, shows a removal only once the server has taken it, and nothing changes on a refusal', async () => {
    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
    const gone = (d: List) => ({ ...d, tasks: d.tasks.filter((t) => t.id !== 't1') });
    let answer!: (v: unknown) => void;
    const taken = write({ key, wait: true, optimistic: gone, send: () => new Promise((res) => (answer = res)) });
    expect(titles()).toEqual(['Plan']);
    answer({});
    await taken;
    expect(titles()).toEqual([]);

    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
    await expect(write({ key, wait: true, optimistic: gone, send: () => Promise.reject(new ApiError(403, 'forbidden', 'No')) })).rejects.toBeInstanceOf(ApiError);
    expect(titles()).toEqual(['Plan']);
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(false);
  });

  it('reads an area with no live topic again after its own write', async () => {
    quietRoot('goals');
    queryClient.setQueryData(['goals', 'list'], { goals: [] });
    await write({ key: ['goals', 'list'], optimistic: (d: object) => d, send: () => Promise.resolve({}) });
    expect(queryClient.getQueryState(['goals', 'list'])?.isInvalidated).toBe(true);
    expect(queryClient.getQueryDefaults(['goals', 'list']).staleTime).toBe(QUIET_STALE_MS);
  });

  it('refuses a change that cannot wait while offline, and shows nothing', async () => {
    connectionChanged('offline');
    const approve = vi.fn(() => Promise.resolve({}));
    await expect(write({ key: ['needs'], optimistic: () => ({ approved: true }), send: approve })).rejects.toBeInstanceOf(
      NeedsConnection,
    );
    expect(queryClient.getQueryData(['needs'])).toBeUndefined();
    expect(approve).not.toHaveBeenCalled();
  });

  it('holds a change while offline and sends it, once, when the connection is back', async () => {
    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
    connectionChanged('offline');
    const send = vi.fn((_key: string) => Promise.resolve({ ok: true }));
    const sent = write({ key, optimistic: rename('Offline edit'), send, offline: 'hold' });
    expect(titles()).toEqual(['Offline edit']);
    expect(heldCount()).toBe(1);
    expect(send).not.toHaveBeenCalled();

    connectionChanged('live');
    await expect(sent).resolves.toEqual({ ok: true });
    expect(send).toHaveBeenCalledTimes(1);
    expect(heldCount()).toBe(0);
    expect(titles()).toEqual(['Offline edit']);
  });

  it('holds a change whose send never reached the server, and resends it with the same Idempotency-Key', async () => {
    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
    const send = vi
      .fn((_key: string) => Promise.resolve({ ok: true }))
      .mockImplementationOnce(() => Promise.reject(new ApiError(0, 'network', 'The server did not answer', true)));
    const sent = write({ key, optimistic: rename('Edit'), send, offline: 'hold' });
    await vi.waitFor(() => expect(heldCount()).toBe(1));
    expect(titles()).toEqual(['Edit']);

    connectionChanged('live');
    await sent;
    expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[1]?.[0]).toBe(send.mock.calls[0]?.[0]);
  });

  it('preserves FIFO order during connecting and active flushHeld() via shouldHold()', async () => {
    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
    const order: string[] = [];
    let releaseFirst!: () => void;
    const send1 = vi.fn(
      () =>
        new Promise<string>((res) => {
          order.push('start-1');
          releaseFirst = () => {
            order.push('end-1');
            res('r1');
          };
        }),
    );
    const send2 = vi.fn(async () => {
      order.push('send-2');
      return 'r2';
    });
    const send3 = vi.fn(async () => {
      order.push('send-3');
      return 'r3';
    });

    // Offline: W1 is held
    connectionChanged('offline');
    const p1 = write({ key, optimistic: rename('E1'), send: send1, offline: 'hold' });
    expect(heldCount()).toBe(1);

    // Transitioning to 'connecting': W2 must queue behind W1 instead of bypassing it
    connectionChanged('connecting');
    expect(shouldHold()).toBe(true);
    const p2 = write({ key, optimistic: rename('E2'), send: send2, offline: 'hold' });
    expect(send2).not.toHaveBeenCalled();
    expect(heldCount()).toBe(2);

    // Back to 'live': flushHeld() starts W1; W3 arriving mid-flush must also queue behind W1 & W2
    connectionChanged('live');
    await vi.waitFor(() => expect(send1).toHaveBeenCalledTimes(1));
    expect(shouldHold()).toBe(true);
    const p3 = write({ key, optimistic: rename('E3'), send: send3, offline: 'hold' });
    expect(send2).not.toHaveBeenCalled();
    expect(send3).not.toHaveBeenCalled();

    releaseFirst();
    await expect(Promise.all([p1, p2, p3])).resolves.toEqual(['r1', 'r2', 'r3']);
    expect(order).toEqual(['start-1', 'end-1', 'send-2', 'send-3']);
  });

  it('retries live-stuck held writes with bounded backoff and cancels timer on offline/signed-out/clearHeld', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
      connectionChanged('live');
      const netErr = () => Promise.reject(new ApiError(0, 'network', 'blip', true));
      const send = vi
        .fn((_k: string) => Promise.resolve({ ok: true }))
        .mockImplementationOnce(netErr)
        .mockImplementationOnce(netErr);

      const sent = write({ key, optimistic: rename('Live blip'), send, offline: 'hold' });
      await Promise.resolve();
      await Promise.resolve();
      expect(heldCount()).toBe(1);

      // 1st retry at 1000ms hits network error -> schedules 2nd retry at 2000ms
      await vi.advanceTimersByTimeAsync(999);
      expect(send).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(send).toHaveBeenCalledTimes(2);
      expect(heldCount()).toBe(1);

      // 2nd retry at 2000ms succeeds
      await vi.advanceTimersByTimeAsync(1999);
      expect(send).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(1);
      await expect(sent).resolves.toEqual({ ok: true });
      expect(send).toHaveBeenCalledTimes(3);
      expect(heldCount()).toBe(0);

      // Timer is cancelled on offline / signed-out / clearHeld
      const sendFail = vi.fn(netErr);
      const p = write({ key, optimistic: rename('Drop'), send: sendFail, offline: 'hold' });
      const settled = p.catch((e: unknown) => e);
      await Promise.resolve();
      await Promise.resolve();
      expect(sendFail).toHaveBeenCalledTimes(1);
      connectionChanged('offline');
      await vi.advanceTimersByTimeAsync(30_000);
      expect(sendFail).toHaveBeenCalledTimes(1); // backoff timer was cancelled on offline
      clearHeld();
      expect(await settled).toBeInstanceOf(Error);
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not resurrect a rejected concurrent write without revert and keeps the query invalidated', async () => {
    queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Original' }] });
    let fail1!: (e: unknown) => void;
    let fail2!: (e: unknown) => void;
    const p1 = write({ key, optimistic: rename('Edit 1'), send: () => new Promise((_, rej) => (fail1 = rej)) });
    const p2 = write({ key, optimistic: rename('Edit 2'), send: () => new Promise((_, rej) => (fail2 = rej)) });
    expect(titles()).toEqual(['Edit 2']);

    fail1(new ApiError(422, 'validation', 'bad 1'));
    await expect(p1).rejects.toBeInstanceOf(ApiError);
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);

    // W2 failing after W1 failed must NOT roll back to W2.before ('Edit 1', which was rejected) or clear isInvalidated
    fail2(new ApiError(422, 'validation', 'bad 2'));
    await expect(p2).rejects.toBeInstanceOf(ApiError);
    expect(titles()).not.toEqual(['Edit 1']);
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
  });

  it('does not wipe live data that arrived while a write on an unpopulated key was in flight', async () => {
    const runs = ['maintenance', 'runs'];
    let fail!: (e: unknown) => void;
    const sent = write({
      key: runs,
      optimistic: (cur: { id: string }[] | undefined) => [{ id: 'tmp:1' }, ...(cur ?? [])],
      send: () => new Promise((_, rej) => (fail = rej)),
    });
    // Live server data lands before the write rejects
    queryClient.setQueryData(runs, [{ id: 'real-1' }]);
    fail(new ApiError(403, 'forbidden', 'No'));
    await expect(sent).rejects.toBeInstanceOf(ApiError);
    expect(queryClient.getQueryData(runs)).toEqual([{ id: 'real-1' }]);
    expect(queryClient.getQueryState(runs)?.isInvalidated).toBe(true);

    // With explicit revert on an unpopulated key when live data arrived: surgically reverts without wiping live data
    const runs2 = ['maintenance', 'runs2'];
    let fail2!: (e: unknown) => void;
    const sent2 = write({
      key: runs2,
      optimistic: (cur: { id: string }[] | undefined) => [{ id: 'tmp:2' }, ...(cur ?? [])],
      revert: (cur: { id: string }[] | undefined) => (cur ?? []).filter((r) => r.id !== 'tmp:2'),
      send: () => new Promise((_, rej) => (fail2 = rej)),
    });
    queryClient.setQueryData(runs2, [{ id: 'tmp:2' }, { id: 'real-2' }]);
    fail2(new ApiError(403, 'forbidden', 'No'));
    await expect(sent2).rejects.toBeInstanceOf(ApiError);
    expect(queryClient.getQueryData(runs2)).toEqual([{ id: 'real-2' }]);
  });

  describe('a sign-out while a write is in flight (FV-17 bug 6)', () => {
    // What sign-out does (live/stream.ts signedOut, start's Sign out): the held queue goes, then every query.
    const signOut = () => {
      clearHeld();
      queryClient.clear();
    };

    it('puts nothing of the signed-out person back when the answer lands afterwards', async () => {
      queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Private plan' }] });
      let answer!: (v: Row) => void;
      const sent = write({
        key,
        optimistic: rename('Mine'),
        send: () => new Promise<Row>((res) => (answer = res)),
        settle: (cur: List | undefined, row: Row) => ({ tasks: [...(cur?.tasks ?? []), row] }),
      });
      signOut();
      answer({ id: 't1', title: 'Private plan v2' });
      await expect(sent).resolves.toEqual({ id: 't1', title: 'Private plan v2' });
      expect(queryClient.getQueryData(key)).toBeUndefined();
      expect(queryClient.getQueryCache().find({ queryKey: key })).toBeUndefined();
    });

    it('puts nothing back when the refusal lands afterwards, revert or not', async () => {
      queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Private plan' }] });
      const other = ['tasks', 'list', { status: 'done' }];
      queryClient.setQueryData<List>(other, { tasks: [{ id: 't2', title: 'Private budget' }] });
      let fail!: (e: unknown) => void;
      let failOther!: (e: unknown) => void;
      const sent = write({ key, optimistic: rename('Mine'), send: () => new Promise((_, rej) => (fail = rej)) });
      const sentOther = write({
        key: other,
        // a remove whose revert puts the person's row back in whatever the list holds then
        optimistic: (cur: List) => ({ tasks: cur.tasks.filter((t) => t.id !== 't2') }),
        revert: (cur: List | undefined) => ({ tasks: [{ id: 't2', title: 'Private budget' }, ...(cur?.tasks ?? [])] }),
        send: () => new Promise((_, rej) => (failOther = rej)),
      });
      signOut();
      fail(new ApiError(409, 'task_changed', 'Changed'));
      failOther(new ApiError(422, 'validation', 'No'));
      await expect(sent).rejects.toBeInstanceOf(ApiError);
      await expect(sentOther).rejects.toBeInstanceOf(ApiError);
      expect(queryClient.getQueryData(key)).toBeUndefined();
      expect(queryClient.getQueryData(other)).toBeUndefined();
    });

    it('puts nothing back for a held write the sign-out dropped', async () => {
      connectionChanged('offline');
      queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Private plan' }] });
      const sent = write({ key, optimistic: rename('Mine'), offline: 'hold', send: () => Promise.resolve({}) });
      expect(heldCount()).toBe(1);
      connectionChanged('signed-out');
      signOut();
      await expect(sent).rejects.toThrow('Signed out before it was sent');
      expect(queryClient.getQueryData(key)).toBeUndefined();
    });

    it('does not hold a write whose send failed on the network after a sign-out', async () => {
      queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Private plan' }] });
      let fail!: (e: unknown) => void;
      const sent = write({ key, optimistic: rename('Mine'), offline: 'hold', send: () => new Promise((_, rej) => (fail = rej)) });
      signOut();
      fail(new ApiError(0, 'network', 'The server did not answer', true));
      await expect(sent).rejects.toBeInstanceOf(ApiError);
      expect(heldCount()).toBe(0);
    });

    it("does not taint the next session's write on the same key", async () => {
      queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Private plan' }] });
      let fail!: (e: unknown) => void;
      const old = write({ key, optimistic: rename('Mine'), send: () => new Promise((_, rej) => (fail = rej)) });
      signOut();
      queryClient.setQueryData<List>(key, { tasks: [{ id: 't1', title: 'Plan' }] });
      const refused = new ApiError(422, 'validation', 'No');
      let failNew!: (e: unknown) => void;
      const fresh = write({ key, optimistic: rename('Theirs'), send: () => new Promise((_, rej) => (failNew = rej)) });
      fail(new ApiError(409, 'task_changed', 'Changed'));
      await expect(old).rejects.toBeInstanceOf(ApiError);
      failNew(refused);
      await expect(fresh).rejects.toBe(refused);
      // untainted, its refusal puts back what the new session read, rather than reading it all again
      expect(titles()).toEqual(['Plan']);
      expect(queryClient.getQueryState(key)?.isInvalidated).toBe(false);
    });

    it('counts sessions: a sign-out by clearHeld or by the stream moves the epoch on, nothing else does', () => {
      const first = sessionEpoch();
      connectionChanged('offline');
      connectionChanged('live');
      expect(sessionEpoch()).toBe(first);
      connectionChanged('signed-out');
      const second = sessionEpoch();
      expect(second).toBeGreaterThan(first);
      clearHeld();
      expect(sessionEpoch()).toBeGreaterThan(second);
    });
  });
});

describe('refetchQuiet', () => {
  afterEach(() => {
    Reflect.deleteProperty(document, 'visibilityState');
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('does not fire network fetches in hidden tabs, deferring active quiet queries to owed', () => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    quietRoot('quiet-hidden-test', Infinity);
    const read = vi.fn(async () => 'fresh');
    queryClient.setQueryData(['quiet-hidden-test'], 'stale');
    const stop = new QueryObserver(queryClient, { queryKey: ['quiet-hidden-test'], queryFn: read, staleTime: Infinity }).subscribe(() => {});
    try {
      refetchQuiet(3_000);
      expect(read).not.toHaveBeenCalled();
      expect(queryClient.getQueryState(['quiet-hidden-test'])?.isInvalidated).toBe(true);
      expect(takeOwed()).toContain(JSON.stringify(['quiet-hidden-test']));
    } finally {
      stop();
    }
  });

  it('staggers visible quiet roots with jitter and cancels pending timers on sign-out', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const rand = vi.spyOn(Math, 'random').mockReturnValue(0.5);
    quietRoot('quiet-jitter-test', Infinity);
    const read = vi.fn(async () => 'fresh');
    queryClient.setQueryData(['quiet-jitter-test'], 'old');
    const stop = new QueryObserver(queryClient, { queryKey: ['quiet-jitter-test'], queryFn: read, staleTime: Infinity }).subscribe(() => {});
    try {
      refetchQuiet(2_000);
      expect(read).not.toHaveBeenCalled();
      vi.advanceTimersByTime(999);
      expect(read).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1);
      expect(read).toHaveBeenCalledTimes(1);

      // Pending staggered invalidations are cancelled on sign-out.
      refetchQuiet(2_000);
      connectionChanged('signed-out');
      vi.advanceTimersByTime(5_000);
      expect(read).toHaveBeenCalledTimes(1);
    } finally {
      stop();
      rand.mockRestore();
    }
  });
});
