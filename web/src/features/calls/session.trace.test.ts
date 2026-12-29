import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { connectionChanged } from '@/data/held';

// The call session, driven through the steps formal/TicoWebCallLifecycle.tla names, with one observation per step in
// the model's words. With VITE_CALL_TRACE=1 each observation is printed as one `CALL_TRACE <run> {json}` line;
// scripts/check_formal.py collects each run as JSON Lines and checks it against the model (`everystate conform`): the
// model and this file change together, or the check fails.
//
// What is observed is what the code really did, through its edges: callState().phase; each start's microphone (the
// getUserMedia promise still out, a track on, or its track stopped), indexed by the model's generation (prime(),
// leave() and a sign-out that hangs up each start one); which starts the server holds (joinCall answered for them, and
// no leaveCall since); whether a room is connected and not disconnected. The join's own step (pc), the stream the
// module holds (held) and the sign-out flag are not visible from outside and are left to the model. A step the model
// has no action for (an event from the room) is not logged: the test checks it changed nothing the model sees.

type Handler = (...a: unknown[]) => void;

const mocks = vi.hoisted(() => ({
  gen: 0,
  joins: [] as { callId: string; gen: number; answered: boolean; left: boolean; ok: (v: unknown) => void }[],
}));

/** A LiveKit room whose connect() waits for the run, and which says whether it is in the room now. */
class FakeRoom {
  static all: FakeRoom[] = [];
  static getLocalDevices = async () => [];
  handlers = new Map<string, Handler>();
  gen = mocks.gen;
  joined = false;
  pendingConnect: (() => void) | null = null;
  localParticipant = { identity: 'human:me', audioLevel: 0, publishTrack: async () => undefined };
  remoteParticipants = new Map();
  canPlaybackAudio = true;
  constructor() {
    FakeRoom.all.push(this);
  }
  startAudio = async () => undefined;
  connect = (): Promise<void> =>
    new Promise<void>((ok) => (this.pendingConnect = ok)).then(() => void (this.joined = true));
  disconnect = async () => void (this.joined = false);
  removeAllListeners = () => {
    this.handlers.clear();
    return this;
  };
  on(e: string, f: Handler) {
    this.handlers.set(e, f);
    return this;
  }
  emit(e: string, ...a: unknown[]) {
    this.handlers.get(e)?.(...a);
  }
}

const fakeLiveKit = {
  Room: FakeRoom,
  LocalAudioTrack: class {
    isMuted = false;
  },
  RoomEvent: Object.fromEntries(
    [
      'ParticipantConnected',
      'ParticipantDisconnected',
      'TrackMuted',
      'TrackUnmuted',
      'ActiveSpeakersChanged',
      'Reconnecting',
      'Reconnected',
      'Disconnected',
      'AudioPlaybackStatusChanged',
      'MediaDevicesChanged',
      'TranscriptionReceived',
      'TrackSubscribed',
      'TrackUnsubscribed',
      'LocalTrackUnpublished',
    ].map((k) => [k, k]),
  ),
  DisconnectReason: { ROOM_DELETED: 'room_deleted' },
  Track: { Source: { Microphone: 'microphone', ScreenShare: 'screen_share' }, Kind: { Audio: 'audio', Video: 'video' } },
};

vi.mock('livekit-client', () => fakeLiveKit);
vi.mock('@/conversation', () => ({ ticoRoomQuery: { queryKey: ['assistant', 'room'] } }));
vi.mock('./queries', () => ({
  callKeys: { one: (id: string) => ['calls', id] },
  clearStage: async () => undefined,
  freshCall: () => undefined,
  joinCall: (callId: string) =>
    new Promise((ok) => mocks.joins.push({ callId, gen: mocks.gen, answered: false, left: false, ok })),
  leaveCall: async (callId: string) => {
    for (const j of mocks.joins) if (j.callId === callId && j.answered) j.left = true;
  },
}));

import type * as session from './session';
import { callState, isActive, join, leave, loadLiveKit, prime, resetCall } from './session';

type Session = Pick<typeof session, 'callState' | 'join' | 'leave' | 'prime' | 'loadLiveKit'>;
const MAX_GEN = 4; // formal/TicoWebCallLifecycle.cfg MaxGen

/** One getUserMedia request: the start (generation) that asked, and its track. */
interface Request {
  gen: number;
  granted: boolean;
  stopped: boolean;
  ok: (s: unknown) => void;
}
let requests: Request[] = [];
const realSetTimeout = globalThis.setTimeout;

async function settled(): Promise<void> {
  // A step runs through several awaits (and a first LiveKit import); a few real macrotasks let all of them finish.
  for (let i = 0; i < 3; i++) await new Promise((r) => realSetTimeout(r, 0));
}

function recorder(run: string, s: Session) {
  const lines: object[] = [];
  const snapshot = () => {
    const mic = Array.from({ length: MAX_GEN }, (_, i) => {
      const r = requests.find((q) => q.gen === i + 1);
      return !r ? 'none' : r.stopped ? 'stopped' : r.granted ? 'on' : 'pending';
    });
    const server = [...new Set(mocks.joins.filter((j) => j.answered && !j.left).map((j) => j.gen))].sort((a, b) => a - b);
    return { phase: s.callState().phase, mic, server, inRoom: FakeRoom.all.some((r) => r.joined) };
  };
  const t = {
    lines,
    observe(action: string | null, params?: number[], extra?: object): void {
      lines.push({ ...(action && { action }), ...(params && { params }), state: { ...snapshot(), ...extra } });
    },
    /** A step the model does not see: nothing it observes may change. */
    unseen(): void {
      const last = lines.at(-1) as { state: Record<string, unknown> };
      const { loading: _, ...seen } = last.state;
      expect(snapshot()).toEqual(seen);
    },
    /** prime() then join(), as a press does: the model's Prime. */
    prime(callId: string, joins = true): void {
      mocks.gen += 1;
      const attempt = s.prime(callId);
      if (joins) void s.join(callId, attempt);
    },
    async primed(callId: string): Promise<void> {
      t.prime(callId);
      t.observe('Prime');
      await settled();
    },
    /** getUserMedia answers: the start's own .then (MicGranted), then join() past `await m` (JoinAfterMic). */
    async grant(g: number, joins = true): Promise<void> {
      const r = requests.find((q) => q.gen === g);
      if (!r) throw new Error(`start ${g} asked for no microphone`);
      const track = { kind: 'audio', stop: () => void (r.stopped = true) };
      r.granted = true;
      r.ok({ getAudioTracks: () => [track], getTracks: () => [track] });
      await settled();
      t.observe('MicGranted', [g]);
      if (joins) t.observe('JoinAfterMic', [g]);
    },
    async serverJoined(g: number): Promise<void> {
      const j = mocks.joins.find((x) => x.gen === g && !x.answered);
      if (!j) throw new Error(`start ${g} never asked the server`);
      j.answered = true;
      j.ok({ token: 'tok', url: 'wss://lk.invalid', call: { bots: [], thread_id: null } });
      await settled();
      t.observe('ServerJoined', [g]);
    },
    async connected(g: number): Promise<void> {
      const room = FakeRoom.all.find((r) => r.gen === g);
      if (!room?.pendingConnect) throw new Error(`start ${g} never connected its room`);
      room.pendingConnect();
      await settled();
      t.observe('Connected', [g]);
    },
    async leave(): Promise<void> {
      mocks.gen += 1;
      await s.leave();
      await settled();
      t.observe('Leave');
    },
    print(): void {
      if (import.meta.env.VITE_CALL_TRACE === '1')
        for (const line of lines) console.info(`CALL_TRACE ${run} ${JSON.stringify(line)}`);
    },
  };
  return t;
}

const real: Session = { callState, join, leave, prime, loadLiveKit };

beforeEach(() => {
  resetCall();
  queryClient.clear();
  mocks.gen = 0;
  FakeRoom.all = [];
  mocks.joins.length = 0;
  requests = [];
  const getUserMedia = () =>
    new Promise((ok) => requests.push({ gen: mocks.gen, granted: false, stopped: false, ok }));
  Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } });
});

afterEach(() => {
  resetCall();
  connectionChanged('connecting');
  document.body.innerHTML = '';
});

it('records a call joined, left, joined again and left while its room connects', async () => {
  const t = recorder('call', real);
  t.observe(null);
  await t.primed('c1');
  await t.grant(1);
  await t.serverJoined(1);
  await t.connected(1);
  expect(callState().phase).toBe('live');
  FakeRoom.all[0]?.emit('ParticipantConnected');
  t.unseen();
  await t.leave();
  // The old room speaks after the hang-up: nothing of it reaches the session.
  FakeRoom.all[0]?.emit('Disconnected', 'room_deleted');
  t.unseen();

  await t.primed('c1');
  await t.grant(3);
  await t.serverJoined(3);
  await t.leave();
  await t.connected(3);
  t.print();
  expect(t.lines).toHaveLength(13);
});

// The schedules the model's counterexamples took (formal/TicoWebCallLifecycle.broken.cfg). Nothing is asserted about
// the microphone or the server here: scripts/check_formal.py compares the run with the model.
it('records a start overtaken at the microphone and a join overtaken at the server', async () => {
  const t = recorder('races', real);
  t.observe(null);
  await t.primed('c1');
  await t.primed('c2');
  await t.grant(1);
  await t.grant(2);
  await t.leave();
  await t.serverJoined(2);
  connectionChanged('signed-out');
  await settled();
  t.observe('SignOut');
  t.print();
  expect(t.lines).toHaveLength(10);
});

it('records a sign-out during a call that is switching to another', async () => {
  const t = recorder('sign-out', real);
  t.observe(null);
  await t.primed('c1');
  await t.grant(1);
  await t.serverJoined(1);
  await t.connected(1);
  await t.primed('c2');
  FakeRoom.all[0]?.emit('Disconnected');
  t.unseen();
  expect(isActive(callState())).toBe(true);
  mocks.gen += 1; // the sign-out hangs up the start in progress
  connectionChanged('signed-out');
  await settled();
  t.observe('SignOut');
  await t.grant(2);
  t.print();
  expect(t.lines).toHaveLength(10);
});

it('records a sign-out during a live call with its room connected and its microphone on', async () => {
  const t = recorder('sign-out-live', real);
  t.observe(null);
  await t.primed('c1');
  await t.grant(1);
  await t.serverJoined(1);
  await t.connected(1);
  expect(callState().phase).toBe('live');
  mocks.gen += 1; // the sign-out hangs up the live call
  connectionChanged('signed-out');
  await settled();
  t.observe('SignOut');
  // The room it left speaks afterwards: nothing of it reaches the session.
  FakeRoom.all[0]?.emit('Reconnected');
  t.unseen();
  t.print();
  expect(t.lines).toHaveLength(7);
});

// A failed LiveKit load must not be kept: loading is "rejected" when loadLiveKit() hands back a promise that has
// already failed, and "none" when it starts a new load.
it('records a start whose LiveKit load fails', async () => {
  vi.resetModules();
  vi.doMock('livekit-client', () => {
    throw new Error('chunk load failed');
  });
  const fresh = await import('./session');
  const t = recorder('load-fail', fresh);
  t.observe(null);
  // Without join(): it would stop at the failed load and call the start lost, a phase the model leaves out.
  t.prime('c1', false);
  t.observe('Prime');
  await settled();
  const p = fresh.loadLiveKit();
  const kept = await Promise.race([p, Promise.resolve('pending')]).then(
    () => false,
    () => true,
  );
  p.catch(() => undefined);
  t.observe('LoadFail', undefined, { loading: kept ? 'rejected' : 'none' });
  await settled();
  await t.grant(1, false);
  await t.leave();
  fresh.resetCall();
  vi.doMock('livekit-client', () => fakeLiveKit);
  t.print();
  expect(t.lines).toHaveLength(5);
});
