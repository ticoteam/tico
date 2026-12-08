import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { meQuery, queryClient } from '@/data';
import { connectionChanged } from '@/data/held';
import type { NativeCallPatch, TicoDesktop, TicoNativeCalls } from '@/desktop';

// The iPhone app's engine (window.tico.calls): native code holds the room and the microphone, the page tells the
// server it joined and left. LiveKit is never loaded in this file: its mock records it if it were.

const mocks = vi.hoisted(() => ({
  joinCall: vi.fn(),
  leaveCall: vi.fn(async (..._a: unknown[]) => undefined),
  freshCall: vi.fn(),
  liveKitLoaded: false,
}));

vi.mock('livekit-client', () => {
  mocks.liveKitLoaded = true;
  return {};
});
vi.mock('@/conversation', () => ({ ticoRoomQuery: { queryKey: ['assistant', 'room'] } }));
vi.mock('./queries', () => ({
  callKeys: { one: (id: string) => ['calls', id] },
  clearStage: vi.fn(async () => undefined),
  freshCall: (...a: unknown[]) => mocks.freshCall(...a),
  joinCall: (...a: unknown[]) => mocks.joinCall(...a),
  leaveCall: (...a: unknown[]) => mocks.leaveCall(...a),
}));

import {
  adoptNativeCall,
  callState,
  giveUp,
  join,
  leave,
  levelOf,
  prime,
  resetCall,
  resumeAtStart,
  resumeNative,
  setMuted,
  showRoutes,
  showScreen,
  useCall,
  watchLevels,
} from './session';

type Joined = Parameters<TicoNativeCalls['join']>[0];
type Patch = Omit<NativeCallPatch, 'callId' | 'attempt'> & Partial<Pick<NativeCallPatch, 'callId' | 'attempt'>>;

function app() {
  let push: ((p: NativeCallPatch) => void) | null = null;
  const calls = {
    join: vi.fn(async (_a: Joined) => undefined),
    leave: vi.fn(async () => undefined),
    setMuted: vi.fn(async () => undefined),
    showRoutes: vi.fn(),
    showScreen: vi.fn(),
    watchLevels: vi.fn(),
    current: vi.fn(async (): Promise<Awaited<ReturnType<TicoNativeCalls['current']>>> => null),
    onState: vi.fn((cb: (p: NativeCallPatch) => void) => {
      push = cb;
      return () => (push = null);
    }),
  } satisfies TicoNativeCalls;
  (window as { tico?: Partial<TicoDesktop> }).tico = { version: '1.0', platform: 'ios', calls };
  // A patch is about the newest join unless it names its own call and attempt.
  const last = (): Pick<NativeCallPatch, 'callId' | 'attempt'> => {
    const a = calls.join.mock.calls.at(-1)?.[0];
    return { callId: a?.callId ?? '', attempt: a?.attempt ?? 0 };
  };
  return { calls, last, push: (p: Patch) => push?.({ ...last(), ...p }) };
}

const ME = 'human:me';

function deferred<T = void>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => (resolve = r));
  return { promise, resolve };
}

const flush = async () => {
  for (let i = 0; i < 10; i++) await Promise.resolve();
};

const getUserMedia = vi.fn();

beforeEach(() => {
  resetCall();
  mocks.liveKitLoaded = false;
  mocks.joinCall.mockReset();
  mocks.joinCall.mockResolvedValue({ token: 'tok', url: 'wss://lk.invalid', call: { title: 'Weekly ops', bots: [], thread_id: null } });
  mocks.leaveCall.mockClear();
  mocks.freshCall.mockClear();
  queryClient.clear();
  queryClient.setQueryData(meQuery.queryKey, { id: ME, email: 'me@acme.example', role: 'person', slug: null });
  getUserMedia.mockReset();
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia, getDisplayMedia: vi.fn() } });
});

afterEach(() => {
  resetCall();
  delete (window as { tico?: unknown }).tico;
});

async function joined(n: ReturnType<typeof app>, id = 'c1') {
  const g = prime(id);
  await join(id, g);
  return n;
}

describe('the native engine', () => {
  it('joins on the server, hands the app the room, and never opens LiveKit or the microphone here', async () => {
    const n = await joined(app());
    expect(mocks.joinCall).toHaveBeenCalledWith('c1');
    expect(n.calls.join).toHaveBeenCalledWith({ callId: 'c1', url: 'wss://lk.invalid', token: 'tok', title: 'Weekly ops', muted: false, me: ME, attempt: expect.any(Number) });
    expect(callState()).toMatchObject({ callId: 'c1', phase: 'live', audioBlocked: false });
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(mocks.liveKitLoaded).toBe(false);

    await leave();
    expect(n.calls.leave).toHaveBeenCalledOnce();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c1');
    expect(callState().phase).toBe('ended');
  });

  it('a page loaded again takes over the app’s call with no second join, and Leave still tells the server', async () => {
    const n = app();
    n.calls.current.mockResolvedValue({ callId: 'c9', attempt: 4, me: ME, state: { phase: 'live', me: ME, others: ['human:sam'], muted: true } });
    expect(await adoptNativeCall(ME)).toBe(true);
    expect(callState()).toMatchObject({ callId: 'c9', phase: 'live', me: 'human:me', others: ['human:sam'], muted: true, audioBlocked: false });
    expect(mocks.joinCall).not.toHaveBeenCalled();
    await leave();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c9');
    expect(n.calls.leave).toHaveBeenCalledOnce();
  });

  it('a page that loaded offline takes over the app’s call once the stream is live again', async () => {
    const n = app();
    n.calls.current.mockResolvedValue({ callId: 'c9', attempt: 4, me: ME, state: { phase: 'live', me: ME } });
    const me = vi
      .spyOn(queryClient, 'fetchQuery')
      .mockRejectedValueOnce(new TypeError('Load failed'))
      .mockResolvedValueOnce({ id: ME, email: 'me@acme.example', role: 'person', slug: null });
    resumeAtStart();
    await flush();
    expect(callState().phase).toBe('idle');
    expect(n.calls.current).not.toHaveBeenCalled();

    // still offline: nothing is asked again until the stream is live
    connectionChanged('connecting');
    await flush();
    expect(me).toHaveBeenCalledTimes(1);
    connectionChanged('live');
    await flush();
    expect(callState()).toMatchObject({ callId: 'c9', phase: 'live' });
    // it asked once more, and listens no longer
    connectionChanged('offline');
    connectionChanged('live');
    await flush();
    expect(me).toHaveBeenCalledTimes(2);
    me.mockRestore();
    await leave();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c9');
  });

  it('a page that loaded signed out hangs up and waits for nothing', async () => {
    const n = app();
    n.calls.current.mockResolvedValue({ callId: 'c9', attempt: 4, me: ME, state: { phase: 'live', me: ME } });
    const me = vi.spyOn(queryClient, 'fetchQuery').mockRejectedValueOnce(Object.assign(new Error('unauthenticated'), { status: 401 }));
    resumeAtStart();
    await flush();
    expect(n.calls.leave).toHaveBeenCalledOnce();
    connectionChanged('live');
    await flush();
    expect(me).toHaveBeenCalledOnce();
    me.mockRestore();
  });

  it('adopts nothing when the app holds no call, or one already over', async () => {
    const n = app();
    expect(await adoptNativeCall(ME)).toBe(false);
    n.calls.current.mockResolvedValue({ callId: 'c9', attempt: 4, me: ME, state: { phase: 'ended' } });
    expect(await adoptNativeCall(ME)).toBe(false);
    expect(callState().phase).toBe('idle');
    await leave();
    expect(mocks.leaveCall).not.toHaveBeenCalled();
  });

  it('a room the server closed ends the call with no leave; a dropped one still tells the server', async () => {
    const n = await joined(app());
    n.push({ ended: { reason: 'room_deleted', byServer: true } });
    expect(callState().phase).toBe('ended');
    expect(mocks.freshCall).toHaveBeenCalledWith('c1');
    await leave();
    expect(mocks.leaveCall).not.toHaveBeenCalled();

    await joined(n, 'c2');
    n.push({ ended: { reason: 'dropped', byServer: false } });
    expect(callState().phase).toBe('lost');
    giveUp();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c2');

    await joined(n, 'c3');
    mocks.leaveCall.mockClear();
    n.push({ ended: { reason: 'duplicate_identity', byServer: false } }); // joined on the desktop: it is that one's now
    expect(callState().phase).toBe('lost');
    giveUp();
    expect(mocks.leaveCall).not.toHaveBeenCalled();
  });

  it('closing the page does not hang up: the call is the app’s', async () => {
    const n = await joined(app());
    window.dispatchEvent(new Event('pagehide'));
    await Promise.resolve();
    expect(n.calls.leave).not.toHaveBeenCalled();
    expect(mocks.leaveCall).not.toHaveBeenCalled();
    expect(callState().phase).toBe('live');
  });

  it('takes the app’s state and levels, mutes through it, and puts the button back when it refuses', async () => {
    const n = await joined(app());
    n.push({ me: 'human:me', others: ['human:sam'], speaking: ['human:sam'], levels: { 'human:sam': 0.5 } });
    expect(callState()).toMatchObject({ others: ['human:sam'], speaking: ['human:sam'] });
    expect(levelOf('human:sam')()).toBe(0.5);
    watchLevels(true);
    expect(n.calls.watchLevels).toHaveBeenLastCalledWith(true);
    watchLevels(false);
    expect(n.calls.watchLevels).toHaveBeenLastCalledWith(false);
    expect(levelOf('human:sam')()).toBe(0);

    await setMuted(true);
    expect(n.calls.setMuted).toHaveBeenCalledWith(true);
    expect(callState().muted).toBe(true);
    n.calls.setMuted.mockRejectedValueOnce(new Error('refused'));
    await setMuted(false);
    expect(callState().muted).toBe(true);
  });

  it('a server join that fails ends here and in the app', async () => {
    const n = app();
    mocks.joinCall.mockResolvedValue({ token: undefined, url: null, call: { title: '', bots: [], thread_id: null } });
    await joined(n);
    expect(callState().phase).toBe('lost');
    expect(n.calls.join).not.toHaveBeenCalled();
    expect(n.calls.leave).toHaveBeenCalled();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c1');
  });

  it('routes and the shared screen open in the app; elsewhere they do nothing', () => {
    const n = app();
    showRoutes();
    showScreen();
    expect(n.calls.showRoutes).toHaveBeenCalledOnce();
    expect(n.calls.showScreen).toHaveBeenCalledOnce();
    delete (window as { tico?: unknown }).tico;
    expect(() => (showRoutes(), showScreen(), watchLevels(true))).not.toThrow();
  });
});

describe('the native engine across accounts, switches and fast presses', () => {
  it('a call the app holds for someone else is hung up, never taken over', async () => {
    const n = app();
    n.calls.current.mockResolvedValue({ callId: 'c9', attempt: 4, me: 'human:sam', state: { phase: 'live', me: 'human:sam' } });
    expect(await resumeNative(ME)).toBe(false);
    expect(callState().phase).toBe('idle');
    expect(n.calls.leave).toHaveBeenCalledOnce();
    expect(mocks.leaveCall).not.toHaveBeenCalled(); // the server's membership is the other account's
  });

  it('a page that comes up signed out, or signs out, hangs up the app’s call', async () => {
    const n = app();
    n.calls.current.mockResolvedValue({ callId: 'c9', attempt: 4, me: ME, state: { phase: 'live', me: ME } });
    await resumeNative(null);
    expect(n.calls.leave).toHaveBeenCalledOnce();
    expect(callState().phase).toBe('idle');

    n.calls.leave.mockClear();
    n.calls.current.mockResolvedValue(null);
    await resumeNative(null);
    expect(n.calls.leave).not.toHaveBeenCalled(); // nothing held: nothing to hang up

    n.calls.current.mockResolvedValue({ callId: 'c9', attempt: 4, me: ME, state: { phase: 'live', me: ME } });
    connectionChanged('signed-out');
    await flush();
    expect(n.calls.leave).toHaveBeenCalledOnce();
  });

  it('a late disconnect of the call before does not touch the one switched to', async () => {
    const n = await joined(app(), 'cA');
    const a = n.last();
    const reachB = deferred<{ token: string; url: string; call: { title: string; bots: never[]; thread_id: null } }>();
    mocks.joinCall.mockReturnValueOnce(reachB.promise);
    const g = prime('cB');
    const joining = join('cB', g);
    n.push({ ...a, ended: { reason: 'dropped', byServer: false } }); // while B is still joining
    expect(callState()).toMatchObject({ callId: 'cB', phase: 'joining' });
    reachB.resolve({ token: 'tok', url: 'wss://lk.invalid', call: { title: '', bots: [], thread_id: null } });
    await joining;
    expect(callState()).toMatchObject({ callId: 'cB', phase: 'live' });
    expect(n.last()).toMatchObject({ callId: 'cB' });

    n.push({ ...a, ended: { reason: 'dropped', byServer: false } }); // and once B is live
    n.push({ ...a, others: ['human:ghost'] });
    expect(callState()).toMatchObject({ callId: 'cB', phase: 'live', others: [] });
    expect(mocks.leaveCall).not.toHaveBeenCalledWith('cB');

    // B's own attempt still speaks for B.
    n.push({ others: ['human:sam'] });
    expect(callState().others).toEqual(['human:sam']);
    n.push({ ended: { reason: 'dropped', byServer: false } });
    expect(callState().phase).toBe('lost');
  });

  it('an ended call the app reported while its current() answer was on the way stays ended', async () => {
    const n = app();
    const answer = deferred<Awaited<ReturnType<TicoNativeCalls['current']>>>();
    n.calls.current.mockReturnValue(answer.promise);
    const adopting = adoptNativeCall(ME);
    await flush();
    n.push({ callId: 'c9', attempt: 7, ended: { reason: 'room_deleted', byServer: true } });
    answer.resolve({ callId: 'c9', attempt: 7, me: ME, state: { phase: 'live', me: ME } });
    expect(await adopting).toBe(false);
    expect(callState().phase).toBe('idle');
    await leave();
    expect(mocks.leaveCall).not.toHaveBeenCalled();
  });

  it('Join again right after Leave waits for the server to hear the leave first', async () => {
    const n = await joined(app());
    const heard = deferred<undefined>();
    mocks.leaveCall.mockReturnValueOnce(heard.promise);
    const leaving = leave();
    const g = prime('c1');
    const joining = join('c1', g);
    await flush();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c1');
    expect(mocks.joinCall).toHaveBeenCalledOnce(); // only the first join so far
    heard.resolve(undefined);
    await leaving;
    await joining;
    expect(mocks.joinCall).toHaveBeenCalledTimes(2);
    expect(mocks.leaveCall.mock.invocationCallOrder[0]).toBeLessThan(mocks.joinCall.mock.invocationCallOrder[1] as number);
    expect(callState()).toMatchObject({ callId: 'c1', phase: 'live' });
    expect(n.calls.join).toHaveBeenCalledTimes(2);
  });

  it('a join waits for every leave of that call still on its way, not just the newest', async () => {
    app();
    type Answer = { token: string; url: string; call: { title: string; bots: never[]; thread_id: null } };
    const answer: Answer = { token: 'tok', url: 'wss://lk.invalid', call: { title: '', bots: [], thread_id: null } };
    const reach1 = deferred<Answer>();
    const reach2 = deferred<Answer>();
    mocks.joinCall.mockReturnValueOnce(reach1.promise).mockReturnValueOnce(reach2.promise);
    const first = join('c1', prime('c1'));
    await flush();
    giveUp();
    const second = join('c1', prime('c1'));
    await flush();
    giveUp();
    // Both server joins land after their presses were given up: each is told the server with its own leave.
    const slow = deferred<undefined>();
    const fast = deferred<undefined>();
    mocks.leaveCall.mockReturnValueOnce(slow.promise).mockReturnValueOnce(fast.promise);
    reach1.resolve(answer);
    await first;
    reach2.resolve(answer);
    await second;
    expect(mocks.leaveCall).toHaveBeenCalledTimes(2);

    const third = join('c1', prime('c1'));
    fast.resolve(undefined);
    await flush();
    expect(mocks.joinCall).toHaveBeenCalledTimes(2); // the slower first leave is still on its way
    slow.resolve(undefined);
    await third;
    expect(mocks.joinCall).toHaveBeenCalledTimes(3);
    expect(callState()).toMatchObject({ callId: 'c1', phase: 'live' });
  });

  it('Join for the call the page took over opens it, with no second join', async () => {
    const n = app();
    n.calls.current.mockResolvedValue({ callId: 'c9', attempt: 4, me: ME, state: { phase: 'live', me: ME } });
    expect(await adoptNativeCall(ME)).toBe(true);
    const g = prime('c9');
    await join('c9', g);
    expect(mocks.joinCall).not.toHaveBeenCalled();
    expect(n.calls.join).not.toHaveBeenCalled();
    expect(callState()).toMatchObject({ callId: 'c9', phase: 'live' });
  });

  it('levels alone never re-render the call’s screens', async () => {
    const n = await joined(app());
    let renders = 0;
    renderHook(() => {
      renders += 1;
      return useCall();
    });
    const before = renders;
    act(() => {
      for (let i = 0; i < 10; i++) n.push({ levels: { 'human:sam': i / 10 } });
    });
    expect(renders).toBe(before);
    expect(levelOf('human:sam')()).toBe(0.9);
    act(() => n.push({ speaking: ['human:sam'] }));
    expect(renders).toBe(before + 1);
  });

  it.each(['mic-refused', 'no-mic'] as const)('the app’s %s shows that screen, not a lost call', async (why) => {
    const n = app();
    n.calls.join.mockRejectedValueOnce(new Error(why));
    await joined(n);
    expect(callState().phase).toBe(why);
    expect(n.calls.leave).toHaveBeenCalled();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c1');
  });

  it.each(['left', 'replaced'] as const)('system hang-up (%s) tells the server /leave and moves cleanly to ended instead of lost', async (reason) => {
    const n = await joined(app());
    act(() => n.push({ ended: { reason, byServer: false } }));
    await flush();
    expect(callState().phase).toBe('ended');
    expect(mocks.leaveCall).toHaveBeenCalledWith('c1');
  });
});
