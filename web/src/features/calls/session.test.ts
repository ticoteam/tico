import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { connectionChanged } from '@/data/held';

// Regression tests for call session state machine:
// - Bug 1 (P0): active call & live microphone tear down on 401 signed-out
// - Bug 7 (P1): MediaStream track leaks & stale joinCall / leave during joining
// - Bug 8 (P1): loadLiveKit() permanent rejection poisoning & mic cleanup on load failure
// - Bug 15 (P2): stale Room TrackSubscribed Audio guard, teardown sink/listener cleanup, shareScreen race

type Handler = (...a: unknown[]) => void;

const mocks = vi.hoisted(() => ({
  joinCall: vi.fn(),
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
    publishTrack: vi.fn(async () => undefined),
    setMicrophoneEnabled: vi.fn(async () => undefined),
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

vi.mock('./queries', () => ({
  callKeys: { one: (id: string) => ['calls', id] },
  clearStage: (...a: unknown[]) => mocks.clearStage(...a),
  freshCall: (...a: unknown[]) => mocks.freshCall(...a),
  joinCall: (...a: unknown[]) => mocks.joinCall(...a),
  leaveCall: (...a: unknown[]) => mocks.leaveCall(...a),
}));

import { callState, forget, isActive, join, leave, loadLiveKit, prime, resetCall, shareScreen } from './session';

function makeTrack() {
  return { kind: 'audio', stop: vi.fn() };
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
  it('tears down an active call and stops the live microphone on 401 signed-out', async () => {
    const micStream = makeStream();
    getUserMedia.mockResolvedValueOnce(micStream);
    prime('c1');
    await join('c1');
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
    fresh.prime('c2');
    await Promise.resolve();
    await Promise.resolve();
    await fresh.join('c2');
    expect(granted2.track.stop).toHaveBeenCalled();
    fresh.resetCall();
    vi.doMock('livekit-client', () => fakeLiveKitModule);
  });

  it('does not tell the server to leave a call the person has already started joining again', async () => {
    const pendingJoin = deferred<{ token: string; url: string; call: { bots: string[]; thread_id: null } }>();
    mocks.joinCall.mockReturnValueOnce(pendingJoin.promise);
    prime('c1');
    const stale = join('c1');
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(1));
    await leave();
    // The person presses join again on the same call before the first answer comes back.
    prime('c1');
    const again = join('c1');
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
    prime('c1');
    const stale = join('c1');
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(1));
    await leave();
    prime('c1');
    const again = join('c1');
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
    prime('c1');
    const joining = join('c1');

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
    prime('c2');
    const j2 = join('c2');
    prime('c3');
    await join('c3');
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
    prime('c-race-1');
    const j1 = join('c-race-1');
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledWith('c-race-1'));
    await leave();
    expect(mocks.leaveCall).not.toHaveBeenCalled();
    pendingJoin.resolve({ token: 't', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
    await j1;
    expect(mocks.leaveCall).toHaveBeenCalledWith('c-race-1');

    // Case B: leave() during 'joining' after joinCall succeeded (while r.connect() is pending)
    mocks.leaveCall.mockClear();
    const pendingConnect = deferred<void>();
    prime('c-race-2');
    const j2 = join('c-race-2');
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
    prime('c1');
    await join('c1');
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
    prime('c2');
    await join('c2');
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

    mod.prime('c-fail');
    await mod.join('c-fail');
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
    prime('c-dup');
    const j1 = join('c-dup');
    // Second prime + join while first join is still in flight
    prime('c-dup');
    const j2 = join('c-dup');

    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(1));
    pendingJoin.resolve({ token: 'tok', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
    await Promise.all([j1, j2]);

    expect(mocks.joinCall).toHaveBeenCalledTimes(1);
    const r = mocks.rooms.at(-1)!;
    expect(r.connect).toHaveBeenCalledTimes(1);
    expect(r.localParticipant.publishTrack).toHaveBeenCalledTimes(1);
    expect(callState().phase).toBe('live');

    // Calling prime + join again while already live must also be a no-op
    prime('c-dup');
    await join('c-dup');
    expect(mocks.joinCall).toHaveBeenCalledTimes(1);
    expect(r.connect).toHaveBeenCalledTimes(1);
    expect(r.localParticipant.publishTrack).toHaveBeenCalledTimes(1);
  });

  it('calls leaveCall and clears joinedOnServer when connect fails or forget() runs with a ghost server join', async () => {
    // Case A: joinCall succeeds, then r.connect() rejects -> catch must notify server leaveCall
    prime('c-fail-connect');
    const r = mocks.rooms.at(-1)!;
    r.connect.mockRejectedValueOnce(new Error('network down'));
    await join('c-fail-connect');
    expect(callState().phase).toBe('lost');
    expect(mocks.leaveCall).toHaveBeenCalledTimes(1);
    expect(mocks.leaveCall).toHaveBeenCalledWith('c-fail-connect');

    // Case B: ghost joinedOnServer left over before mic refusal -> forget() must notify server leaveCall
    mocks.leaveCall.mockClear();
    const firstJoin = deferred<{ token: string; url: string; call: { bots: string[]; thread_id: null } }>();
    mocks.joinCall.mockReturnValueOnce(firstJoin.promise);
    prime('c-ghost');
    const stale = join('c-ghost');
    await vi.waitFor(() => expect(mocks.joinCall).toHaveBeenCalledTimes(2));
    await leave();

    const secondMic = deferred<ReturnType<typeof makeStream>>();
    getUserMedia.mockReturnValueOnce(secondMic.promise);
    prime('c-ghost');
    const second = join('c-ghost');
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
});

// Ensure loadLiveKit stays referenced in static import check
void loadLiveKit;
