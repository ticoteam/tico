import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { connectionChanged } from '@/data/held';
import type { Ctx } from '@/actions';

// Regression tests for call session state machine:
// - Bug 1 (P0): active call & live microphone tear down on 401 signed-out
// - Bug 7 (P1): MediaStream track leaks & stale joinCall / leave during joining
// - Bug 8 (P1): loadLiveKit() permanent rejection poisoning & mic cleanup on load failure
// - Bug 15 (P2): stale Room TrackSubscribed Audio guard, teardown sink/listener cleanup, shareScreen race

type Handler = (...a: unknown[]) => void;

const mocks = vi.hoisted(() => ({
  joinCall: vi.fn(),
  startCall: vi.fn(),
  leaveCall: vi.fn(async (..._a: unknown[]) => undefined),
  freshCall: vi.fn(),
  clearStage: vi.fn(async (..._a: unknown[]) => undefined),
  failLiveKit: false,
  rooms: [] as FakeRoom[],
}));

class FakeRoom {
  handlers = new Map<string, Handler>();
  localParticipant = {
    identity: 'human:me',
    audioLevel: 0,
    publishTrack: vi.fn(async (): Promise<void> => undefined),
    setMicrophoneEnabled: vi.fn(async (_enabled: boolean): Promise<void> => undefined),
    setScreenShareEnabled: vi.fn(async (): Promise<void> => undefined),
    getTrackPublication: vi.fn(() => undefined),
  };
  remoteParticipants = new Map();
  canPlaybackAudio = true;
  startAudio = vi.fn(async () => undefined);
  connect = vi.fn(async (): Promise<void> => undefined);
  disconnect = vi.fn(async () => undefined);
  removeAllListeners = vi.fn(() => {
    this.handlers.clear();
    return this;
  });
  switchActiveDevice = vi.fn(async () => true);
  static getLocalDevices = vi.fn(async () => []);
  constructor() {
    mocks.rooms.push(this);
  }
  on(e: string, f: Handler) {
    this.handlers.set(e, f);
    return this;
  }
  emit(e: string, ...a: unknown[]) {
    this.handlers.get(e)?.(...a);
  }
  getParticipantByIdentity() {
    return undefined;
  }
}

const fakeLiveKitModule = {
  Room: FakeRoom,
  LocalAudioTrack: class {
    isMuted = false;
    constructor(readonly mediaStreamTrack: ReturnType<typeof makeTrack>) {}
    async mute() {
      this.isMuted = true;
      this.mediaStreamTrack.enabled = false;
    }
    async unmute() {
      this.isMuted = false;
      this.mediaStreamTrack.enabled = true;
    }
  },
  RoomEvent: {
    ParticipantConnected: 'ParticipantConnected',
    ParticipantDisconnected: 'ParticipantDisconnected',
    TrackMuted: 'TrackMuted',
    TrackUnmuted: 'TrackUnmuted',
    ActiveSpeakersChanged: 'ActiveSpeakersChanged',
    Reconnecting: 'Reconnecting',
    Reconnected: 'Reconnected',
    Disconnected: 'Disconnected',
    AudioPlaybackStatusChanged: 'AudioPlaybackStatusChanged',
    MediaDevicesChanged: 'MediaDevicesChanged',
    TranscriptionReceived: 'TranscriptionReceived',
    TrackSubscribed: 'TrackSubscribed',
    TrackUnsubscribed: 'TrackUnsubscribed',
    LocalTrackUnpublished: 'LocalTrackUnpublished',
  },
  DisconnectReason: { ROOM_DELETED: 'room_deleted' },
  Track: {
    Source: { Microphone: 'microphone', ScreenShare: 'screen_share' },
    Kind: { Audio: 'audio', Video: 'video' },
  },
};

vi.mock('livekit-client', () => {
  if (mocks.failLiveKit) throw new Error('chunk load failed');
  return fakeLiveKitModule;
});

vi.mock('@/conversation', () => ({
  ticoRoomQuery: { queryKey: ['assistant', 'room'] },
}));

vi.mock('@/actions', async () => import('@/actions/types'));

vi.mock('./queries', () => ({
  callKeys: { one: (id: string) => ['calls', id] },
  clearStage: (...a: unknown[]) => mocks.clearStage(...a),
  freshCall: (...a: unknown[]) => mocks.freshCall(...a),
  joinCall: (...a: unknown[]) => mocks.joinCall(...a),
  startCall: (...a: unknown[]) => mocks.startCall(...a),
  leaveCall: (...a: unknown[]) => mocks.leaveCall(...a),
}));

import { joinCallAction, startCallAction } from './actions';
import { callState, forget, isActive, join, leave, loadLiveKit, prime, resetCall, setMuted, shareScreen } from './session';

function makeTrack() {
  return { kind: 'audio', enabled: true, stop: vi.fn() };
}
function makeStream(track = makeTrack()) {
  return {
    track,
    getAudioTracks: () => [track],
    getTracks: () => [track],
  };
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const getUserMedia = vi.fn();

beforeEach(() => {
  resetCall();
  queryClient.clear();
  mocks.rooms.length = 0;
  mocks.failLiveKit = false;
  mocks.startCall.mockReset();
  mocks.joinCall.mockReset();
  mocks.joinCall.mockResolvedValue({ token: 'tok', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
  mocks.leaveCall.mockReset();
  mocks.leaveCall.mockResolvedValue(undefined);
  getUserMedia.mockReset();
  getUserMedia.mockImplementation(async () => makeStream());
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } });
});

afterEach(() => {
  resetCall();
  document.body.innerHTML = '';
  vi.restoreAllMocks();
});

describe('call session state machine', () => {
  it('publishes a muted microphone when mute is pressed during connection', async () => {
    await loadLiveKit();
    const mic = makeStream();
    getUserMedia.mockResolvedValueOnce(mic);
    const attempt = prime('c1');
    const r = mocks.rooms.at(-1)!;
    const connection = deferred<void>();
    r.connect.mockReturnValueOnce(connection.promise);
    const joining = join('c1', attempt);
    await vi.waitFor(() => expect(r.connect).toHaveBeenCalled());
    await setMuted(true);
    let enabledAtPublish: boolean | undefined;
    r.localParticipant.publishTrack.mockImplementationOnce(async () => {
      enabledAtPublish = mic.track.enabled;
    });

    connection.resolve();
    await joining;

    expect(enabledAtPublish).toBe(false);
    expect(callState()).toMatchObject({ phase: 'live', muted: true });
  });

  it.each([false, true])('applies a mute toggle during publication (initially muted: %s)', async (initiallyMuted) => {
    await loadLiveKit();
    const mic = makeStream();
    getUserMedia.mockResolvedValueOnce(mic);
    const attempt = prime('c1');
    const r = mocks.rooms.at(-1)!;
    const publication = deferred<void>();
    r.localParticipant.publishTrack.mockReturnValueOnce(publication.promise);
    await setMuted(initiallyMuted);
    const joining = join('c1', attempt);
    await vi.waitFor(() => expect(r.localParticipant.publishTrack).toHaveBeenCalled());

    expect(mic.track.enabled).toBe(!initiallyMuted);
    await setMuted(!initiallyMuted);
    publication.resolve();
    await joining;

    expect(mic.track.enabled).toBe(initiallyMuted);
    expect(callState()).toMatchObject({ phase: 'live', muted: !initiallyMuted });
  });

  it('ignores a rejected mute operation from a superseded room', async () => {
    await join('c1', prime('c1'));
    const mute = deferred<void>();
    mocks.rooms.at(-1)!.localParticipant.setMicrophoneEnabled.mockReturnValueOnce(mute.promise);
    const unmuting = setMuted(false);
    await join('c2', prime('c2'));

    mute.reject(new Error('old room disconnected'));
    await unmuting;

    expect(callState()).toMatchObject({ callId: 'c2', phase: 'live', muted: false });
  });

  it('keeps a superseded join and cleanup away from the newer primed room', async () => {
    await loadLiveKit();
    const oldMic = makeStream();
    const newMic = makeStream();
    getUserMedia.mockResolvedValueOnce(oldMic).mockResolvedValueOnce(newMic);
    const old = prime(null);
    const current = prime('c2');

    await join('c1', old);
    await leave(old);
    expect(callState()).toMatchObject({ callId: 'c2', phase: 'joining' });
    expect(newMic.track.stop).not.toHaveBeenCalled();

    await join('c2', current);
    expect(oldMic.track.stop).toHaveBeenCalled();
    expect(mocks.joinCall.mock.calls).toEqual([['c2']]);
    expect(callState()).toMatchObject({ callId: 'c2', phase: 'live' });
  });

  it.each(['resolves', 'rejects'])('keeps an incoming Answer when the previous Start %s late', async (result) => {
    const create = deferred<{ id: string }>();
    mocks.startCall.mockReturnValueOnce(create.promise);
    const navigation = deferred<void>();
    const navigate = vi.fn().mockReturnValueOnce(navigation.promise);
    const ctx = { queryClient, router: { state: { location: { pathname: '/', searchStr: '' } }, navigate } } as unknown as Ctx;

    const start = startCallAction.run(ctx, { with: [] });
    const answer = joinCallAction.run(ctx, { id: 'incoming' });
    if (result === 'resolves') {
      create.resolve({ id: 'outgoing' });
      await start;
    } else {
      create.reject(new Error('call could not be started'));
      await expect(start).rejects.toThrow('call could not be started');
    }
    expect(callState()).toMatchObject({ callId: 'incoming', phase: 'joining' });
    expect(navigate.mock.calls).toEqual([[{ to: '/call/$room', params: { room: 'incoming' } }]]);

    navigation.resolve();
    await answer;
    expect(mocks.joinCall.mock.calls).toEqual([['incoming']]);
    expect(callState()).toMatchObject({ callId: 'incoming', phase: 'live' });
  });

  it('leaves the server call if connect emits Disconnected and then rejects', async () => {
    await loadLiveKit();
    const attempt = prime('c1');
    const r = mocks.rooms.at(-1)!;
    r.connect.mockImplementationOnce(async () => {
      r.emit('Disconnected');
      throw new Error('network down');
    });

    await join('c1', attempt);

    expect(callState().phase).toBe('lost');
    expect(mocks.leaveCall.mock.calls).toEqual([['c1']]);
  });

  it('tears down an active call and stops the live microphone on 401 signed-out', async () => {
    const micStream = makeStream();
    getUserMedia.mockResolvedValueOnce(micStream);
    await join('c1', prime('c1'));
    expect(callState().phase).toBe('live');
    expect(isActive(callState())).toBe(true);
    const r = mocks.rooms.at(-1)!;

    connectionChanged('signed-out');
    await vi.waitFor(() => expect(callState().phase).toBe('ended'));

    expect(isActive(callState())).toBe(false);
    expect(micStream.track.stop).toHaveBeenCalledTimes(1);
    expect(r.disconnect).toHaveBeenCalledTimes(1);
    expect(r.removeAllListeners).toHaveBeenCalledTimes(1);
    expect(mocks.leaveCall).toHaveBeenCalledWith('c1');
  });

  it('stops a microphone that was granted before the room was ready when sign-out or a failed LiveKit load ends the start', async () => {
    // Sign-out: the microphone is granted while LiveKit still loads, then the session expires before join() reaches it.
    const granted = makeStream();
    getUserMedia.mockResolvedValueOnce(granted);
    prime('c1');
    await Promise.resolve();
    await Promise.resolve();
    connectionChanged('signed-out');
    await vi.waitFor(() => expect(callState().phase).toBe('ended'));
    expect(granted.track.stop).toHaveBeenCalled();

    // Failed LiveKit load: join() gives up before it ever reads the microphone.
    resetCall();
    vi.resetModules();
    vi.doMock('livekit-client', () => {
      throw new Error('chunk load failed');
    });
    const fresh = await import('./session');
    const granted2 = makeStream();
    getUserMedia.mockResolvedValueOnce(granted2);
    const attempt = fresh.prime('c2');
    await Promise.resolve();
    await Promise.resolve();
    await fresh.join('c2', attempt);
    expect(granted2.track.stop).toHaveBeenCalled();
    fresh.resetCall();
    vi.doMock('livekit-client', () => fakeLiveKitModule);
  });

  it('does not tell the server to leave a call the person has already started joining again', async () => {
    const pendingJoin = deferred<{ token: string; url: string; call: { bots: string[]; thread_id: null } }>();
    mocks.joinCall.mockReturnValueOnce(pendingJoin.promise);
    const stale = join('c1', prime('c1'));
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(1));
    await leave();
    // The person presses join again on the same call before the first answer comes back.
    const again = join('c1', prime('c1'));
    pendingJoin.resolve({ token: 't', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
    await stale;
    await again;
    expect(mocks.leaveCall).not.toHaveBeenCalled();
    expect(callState().phase).toBe('live');
  });

  it('tells the server on leave when only the overtaken join of the same call reached it', async () => {
    const firstJoin = deferred<{ token: string; url: string; call: { bots: string[]; thread_id: null } }>();
    const secondJoin = deferred<{ token: string; url: string; call: { bots: string[]; thread_id: null } }>();
    mocks.joinCall.mockReturnValueOnce(firstJoin.promise).mockReturnValueOnce(secondJoin.promise);
    const stale = join('c1', prime('c1'));
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(1));
    await leave();
    const again = join('c1', prime('c1'));
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(2));
    // The first answer lands while the second start is still waiting for its own: the server has us joined.
    firstJoin.resolve({ token: 't', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
    await stale;
    expect(mocks.leaveCall).not.toHaveBeenCalled();
    // The person gives up before the second answer: the server must hear it.
    await leave();
    expect(mocks.leaveCall).toHaveBeenCalledWith('c1');
    secondJoin.resolve({ token: 't', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
    await again;
  });

  it('stops microphone tracks if leave() or another prime() races with pending getUserMedia', async () => {
    const firstMic = deferred<ReturnType<typeof makeStream>>();
    getUserMedia.mockReturnValueOnce(firstMic.promise);
    const joining = join('c1', prime('c1'));

    // Leave while getUserMedia is still pending
    await leave();
    expect(callState().phase).toBe('ended');

    const leaked = makeStream();
    firstMic.resolve(leaked);
    await joining;
    await Promise.resolve();
    expect(leaked.track.stop).toHaveBeenCalled();

    // Prime a second call while first call's getUserMedia is pending
    const slowMic = deferred<ReturnType<typeof makeStream>>();
    const fastMic = makeStream();
    getUserMedia.mockReturnValueOnce(slowMic.promise).mockResolvedValueOnce(fastMic);
    const j2 = join('c2', prime('c2'));
    await join('c3', prime('c3'));
    const staleStream = makeStream();
    slowMic.resolve(staleStream);
    await j2;
    await Promise.resolve();
    expect(staleStream.track.stop).toHaveBeenCalled();
    expect(fastMic.track.stop).not.toHaveBeenCalled();
    expect(callState().callId).toBe('c3');
    expect(callState().phase).toBe('live');
  });

  it('notifies server leaveCall when leave() races with pending joinCall or runs during joining after joinCall', async () => {
    // Case A: leave() while joinCall() is in flight -> stale joinCall resolution immediately sends leaveCall
    const pendingJoin = deferred<{ token: string; url: string; call: { bots: string[]; thread_id: null } }>();
    mocks.joinCall.mockReturnValueOnce(pendingJoin.promise);
    const j1 = join('c-race-1', prime('c-race-1'));
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledWith('c-race-1'));
    await leave();
    expect(mocks.leaveCall).not.toHaveBeenCalled();
    pendingJoin.resolve({ token: 't', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
    await j1;
    expect(mocks.leaveCall).toHaveBeenCalledWith('c-race-1');

    // Case B: leave() during 'joining' after joinCall succeeded (while r.connect() is pending)
    mocks.leaveCall.mockClear();
    const pendingConnect = deferred<void>();
    const j2 = join('c-race-2', prime('c-race-2'));
    await vi.waitFor(() => expect(mocks.rooms.length).toBeGreaterThanOrEqual(2));
    const r2 = mocks.rooms.at(-1)!;
    r2.connect.mockReturnValueOnce(pendingConnect.promise);
    await vi.waitFor(() => expect(r2.connect).toHaveBeenCalled());
    expect(callState().phase).toBe('joining');

    await leave();
    expect(mocks.leaveCall).toHaveBeenCalledTimes(1);
    expect(mocks.leaveCall).toHaveBeenCalledWith('c-race-2');

    pendingConnect.resolve();
    await j2;
    expect(r2.disconnect).toHaveBeenCalled();
  });

  it('guards TrackSubscribed Audio with mine(), clears sink & room listeners on teardown, and disables screen share on stale room', async () => {
    await join('c1', prime('c1'));
    const r1 = mocks.rooms.at(-1)!;

    // Attach an audio track to the active room -> goes into hidden sink
    const audioEl1 = document.createElement('audio');
    const audioTrack1 = { kind: 'audio', source: 'microphone', attach: vi.fn(() => audioEl1), detach: vi.fn(() => [audioEl1]) };
    r1.emit('TrackSubscribed', audioTrack1, {}, { identity: 'human:ana' });
    expect(document.querySelectorAll('audio')).toHaveLength(1);

    // Start screen sharing, then leave before setScreenShareEnabled(true) resolves
    const pendingShare = deferred<void>();
    r1.localParticipant.setScreenShareEnabled.mockReturnValueOnce(pendingShare.promise);
    const sharePromise = shareScreen(true);
    await leave();

    // teardown() cleared sink children and called removeAllListeners()
    expect(document.querySelectorAll('audio')).toHaveLength(0);
    expect(r1.removeAllListeners).toHaveBeenCalledTimes(1);

    // Stale room resolving shareScreen(true) disables screen share on that stale room and returns false
    pendingShare.resolve();
    expect(await sharePromise).toBe(false);
    expect(r1.localParticipant.setScreenShareEnabled).toHaveBeenCalledWith(false, { audio: false });
    expect(callState().sharing).toBe(false);

    // Stale room emitting TrackSubscribed for Audio (even if a listener survived) must be ignored
    const staleAttach = vi.fn(() => document.createElement('audio'));
    const r2Before = mocks.rooms.length;
    await join('c2', prime('c2'));
    expect(mocks.rooms.length).toBeGreaterThan(r2Before);
    const r2 = mocks.rooms.at(-1)!;
    // Capture the TrackSubscribed handler before teardown strips it, to verify mine() guard directly
    const subscribedHandler = r2.handlers.get('TrackSubscribed')!;
    await leave();
    subscribedHandler({ kind: 'audio', source: 'microphone', attach: staleAttach }, {}, { identity: 'human:ghost' });
    expect(staleAttach).not.toHaveBeenCalled();
    expect(document.querySelectorAll('audio')).toHaveLength(0);
  });

  it('does not poison loadLiveKit() on rejection and stops pending mic tracks when LiveKit fails to load', async () => {
    vi.resetModules();
    vi.doMock('livekit-client', () => {
      throw new Error('chunk load failed');
    });
    const mod = await import('./session');
    const leaked = makeStream();
    const pendingMic = deferred<ReturnType<typeof makeStream>>();
    getUserMedia.mockReturnValueOnce(pendingMic.promise);

    await mod.join('c-fail', mod.prime('c-fail'));
    expect(mod.callState().phase).toBe('lost');

    pendingMic.resolve(leaked);
    await Promise.resolve();
    await Promise.resolve();
    expect(leaked.track.stop).toHaveBeenCalled();

    // Subsequent loadLiveKit() retries instead of returning the permanently rejected promise
    vi.doMock('livekit-client', () => fakeLiveKitModule);
    await expect(mod.loadLiveKit()).resolves.toBeDefined();
    mod.resetCall();
  });

  it('ignores concurrent join() and duplicate join() for the same active callId', async () => {
    const pendingJoin = deferred<{ token: string; url: string; call: { bots: string[]; thread_id: null } }>();
    mocks.joinCall.mockReturnValueOnce(pendingJoin.promise);
    const j1 = join('c-dup', prime('c-dup'));
    // Second prime + join while first join is still in flight
    const j2 = join('c-dup', prime('c-dup'));

    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(1));
    pendingJoin.resolve({ token: 'tok', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
    await Promise.all([j1, j2]);

    expect(mocks.joinCall).toHaveBeenCalledTimes(1);
    const r = mocks.rooms.at(-1)!;
    expect(r.connect).toHaveBeenCalledTimes(1);
    expect(r.localParticipant.publishTrack).toHaveBeenCalledTimes(1);
    expect(callState().phase).toBe('live');

    // Calling prime + join again while already live must also be a no-op
    await join('c-dup', prime('c-dup'));
    expect(mocks.joinCall).toHaveBeenCalledTimes(1);
    expect(r.connect).toHaveBeenCalledTimes(1);
    expect(r.localParticipant.publishTrack).toHaveBeenCalledTimes(1);
  });

  it('calls leaveCall and clears joinedOnServer when connect fails or forget() runs with a ghost server join', async () => {
    // Case A: joinCall succeeds, then r.connect() rejects -> catch must notify server leaveCall
    const failed = prime('c-fail-connect');
    const r = mocks.rooms.at(-1)!;
    r.connect.mockRejectedValueOnce(new Error('network down'));
    await join('c-fail-connect', failed);
    expect(callState().phase).toBe('lost');
    expect(mocks.leaveCall).toHaveBeenCalledTimes(1);
    expect(mocks.leaveCall).toHaveBeenCalledWith('c-fail-connect');

    // Case B: ghost joinedOnServer left over before mic refusal -> forget() must notify server leaveCall
    mocks.leaveCall.mockClear();
    const firstJoin = deferred<{ token: string; url: string; call: { bots: string[]; thread_id: null } }>();
    mocks.joinCall.mockReturnValueOnce(firstJoin.promise);
    const stale = join('c-ghost', prime('c-ghost'));
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(2));
    await leave();

    const secondMic = deferred<ReturnType<typeof makeStream>>();
    getUserMedia.mockReturnValueOnce(secondMic.promise);
    const second = join('c-ghost', prime('c-ghost'));
    // Stale join resolves while second start is active -> sets joinedOnServer = 'c-ghost'
    firstJoin.resolve({ token: 't', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
    await stale;
    expect(mocks.leaveCall).not.toHaveBeenCalled();

    // Second start fails at mic permission -> phase becomes 'mic-refused' (inactive), joinedOnServer still set
    secondMic.reject(new DOMException('Denied', 'NotAllowedError'));
    await second;
    expect(callState().phase).toBe('mic-refused');

    forget();
    expect(callState().phase).toBe('idle');
    expect(mocks.leaveCall).toHaveBeenCalledTimes(1);
    expect(mocks.leaveCall).toHaveBeenCalledWith('c-ghost');
  });

  it('clears sharing, screen, and chat on unexpected disconnect', async () => {
    mocks.joinCall.mockResolvedValueOnce({ token: 't', url: 'wss://lk.invalid', call: { bots: ['bot:a'], thread_id: 'th1' } });
    await join('c-disc', prime('c-disc'));
    const r = mocks.rooms.at(-1)!;
    await shareScreen(true);
    r.emit('TrackSubscribed', { kind: 'video', source: 'screen_share', attach: () => document.createElement('video'), detach: () => [] }, {}, { identity: 'human:other' });
    expect(callState().sharing).toBe(true);
    expect(callState().screen).toBe('human:other');
    expect(callState().chat).toBe('thread:th1');

    r.emit('Disconnected');
    expect(callState().phase).toBe('lost');
    expect(callState().sharing).toBe(false);
    expect(callState().screen).toBeNull();
    expect(callState().chat).toBeNull();
  });

  it('serializes rapid setMuted toggles and syncs external local mic TrackMuted events', async () => {
    await join('c-mute', prime('c-mute'));
    const r = mocks.rooms.at(-1)!;
    const first = deferred<void>();
    const calls: boolean[] = [];
    r.localParticipant.setMicrophoneEnabled
      .mockImplementationOnce(async (enabled: boolean) => {
        calls.push(enabled);
        await first.promise;
      })
      .mockImplementationOnce(async (enabled: boolean) => {
        calls.push(enabled);
      });

    const p1 = setMuted(true);
    const p2 = setMuted(false);
    // Second call waits for the first to finish instead of racing out of order
    expect(calls).toEqual([false]);
    first.resolve();
    await Promise.all([p1, p2]);
    expect(calls).toEqual([false, true]);
    expect(callState().muted).toBe(false);

    // External mute (e.g. OS/headset) updates callState().muted
    r.emit('TrackMuted', { source: 'microphone' }, r.localParticipant);
    expect(callState().muted).toBe(true);
    r.emit('TrackUnmuted', { source: 'microphone' }, r.localParticipant);
    expect(callState().muted).toBe(false);
  });
});

// Ensure loadLiveKit stays referenced in static import check
void loadLiveKit;
