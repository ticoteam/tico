import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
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

import { adoptNativeCall, callState, canShare, giveUp, join, leave, levelOf, prime, resetCall, setMuted, showRoutes, showScreen, watchLevels } from './session';

function app() {
  let push: ((p: NativeCallPatch) => void) | null = null;
  const calls = {
    join: vi.fn(async () => undefined),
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
  return { calls, push: (p: NativeCallPatch) => push?.(p) };
}

const getUserMedia = vi.fn();

beforeEach(() => {
  resetCall();
  mocks.liveKitLoaded = false;
  mocks.joinCall.mockReset();
  mocks.joinCall.mockResolvedValue({ token: 'tok', url: 'wss://lk.invalid', call: { title: 'Weekly ops', bots: [], thread_id: null } });
  mocks.leaveCall.mockClear();
  mocks.freshCall.mockClear();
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
    expect(n.calls.join).toHaveBeenCalledWith({ callId: 'c1', url: 'wss://lk.invalid', token: 'tok', title: 'Weekly ops', muted: false });
    expect(callState()).toMatchObject({ callId: 'c1', phase: 'live', audioBlocked: false });
    expect(getUserMedia).not.toHaveBeenCalled();
    expect(mocks.liveKitLoaded).toBe(false);
    expect(canShare()).toBe(false);

    await leave();
    expect(n.calls.leave).toHaveBeenCalledOnce();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c1');
    expect(callState().phase).toBe('ended');
  });

  it('a page loaded again takes over the app’s call with no second join, and Leave still tells the server', async () => {
    const n = app();
    n.calls.current.mockResolvedValue({ callId: 'c9', state: { phase: 'live', me: 'human:me', others: ['human:sam'], muted: true } });
    expect(await adoptNativeCall()).toBe(true);
    expect(callState()).toMatchObject({ callId: 'c9', phase: 'live', me: 'human:me', others: ['human:sam'], muted: true, audioBlocked: false });
    expect(mocks.joinCall).not.toHaveBeenCalled();
    await leave();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c9');
    expect(n.calls.leave).toHaveBeenCalledOnce();
  });

  it('adopts nothing when the app holds no call, or one already over', async () => {
    const n = app();
    expect(await adoptNativeCall()).toBe(false);
    n.calls.current.mockResolvedValue({ callId: 'c9', state: { phase: 'ended' } });
    expect(await adoptNativeCall()).toBe(false);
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
