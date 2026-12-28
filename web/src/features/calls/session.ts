// The one call this window is in: one LiveKit room, held outside React so the press that starts it can open the
// microphone and unlock sound inside the press itself (platforms.md: Safari allows both only there). Nothing here
// joins or opens the microphone by itself: prime() runs from a person's press, and join() follows it.
// LiveKit loads on demand (it is most of a megabyte): the first press asks for it; the microphone is still asked for
// inside the press, and sound a browser held back waits for "Play audio".
// Two engines move the audio under one CallState store. The web engine is livekit-client in this page (a browser, the
// desktop app). The native engine is the iPhone app's (window.tico.calls): native code holds the room, the microphone
// and the audio session, and pushes state here. The page still tells the server it joined and left, and draws every
// call screen; it never loads livekit-client or asks for the microphone itself.
import { useSyncExternalStore } from 'react';
import type * as LiveKitModule from 'livekit-client';
import type { DisconnectReason, LocalTrackPublication, Participant, RemoteParticipant, RemoteTrack, Room, TranscriptionSegment } from 'livekit-client';
import type { Call } from '@/api/schema';
import { ticoRoomQuery } from '@/conversation';
import { nativeCalls, type NativeCallPatch, type NativeCallState, type TicoNativeCalls } from '@/desktop';
import { meQuery, onConnectionStatus, queryClient } from '@/data';
import { callKeys, clearStage, freshCall, joinCall, leaveCall } from './queries';

type LiveKit = typeof LiveKitModule;
let lk: LiveKit | null = null;
let loading: Promise<LiveKit> | null = null;
/** LiveKit, loaded once. A page that may start a call can call it early so the first press finds it ready. */
export const loadLiveKit = (): Promise<LiveKit> =>
  (loading ??= import('livekit-client').then(
    (m) => (lk = m),
    (err) => {
      loading = null;
      throw err;
    },
  ));

export type Phase = 'idle' | 'joining' | 'live' | 'reconnecting' | 'lost' | 'ended' | 'mic-refused' | 'no-mic';

export interface CallState {
  callId: string | null;
  phase: Phase;
  muted: boolean;
  /** My identity in the room (the actor id). */
  me: string | null;
  /** Everyone else in the room, in the order they came: people (their actor ids). */
  others: string[];
  /** The call's agents speak through one participant of their own (backend/modules/channels/calls/call_media.py RECORDER_PREFIX); its level is theirs. */
  voice: string | null;
  speaking: string[];
  mutedIds: string[];
  /** The browser held sound back until a press: "Play audio". */
  audioBlocked: boolean;
  devices: { id: string; label: string }[];
  deviceId: string | null;
  /** The last words heard, when the server sends a transcript. */
  caption: { who: string; text: string } | null;
  startedAt: number | null;
  /** My screen is going out to the call. */
  sharing: boolean;
  /** Whose shared screen this window is receiving. */
  screen: string | null;
  /** The bar shows what is said (Captions). */
  captions: boolean;
  /** A call with agents (not Tico's own): its chat, `thread:<id>`, beside the page while the bar shows; null once closed. */
  chat: string | null;
}

const IDLE: CallState = {
  callId: null,
  phase: 'idle',
  muted: false,
  me: null,
  others: [],
  voice: null,
  speaking: [],
  mutedIds: [],
  audioBlocked: false,
  devices: [],
  deviceId: null,
  caption: null,
  startedAt: null,
  sharing: false,
  screen: null,
  captions: true,
  chat: null,
};
const MIC_KEY = 'tico-next:call-mic';
const VOICE_PREFIX = 'tico-recorder-';

let state: CallState = IDLE;
const subs = new Set<() => void>();
const set = (patch: Partial<CallState>) => {
  state = { ...state, ...patch };
  subs.forEach((f) => f());
};

let room: Room | null = null;
/** The room prime() made, once LiveKit is loaded. */
let ready: Promise<Room | null> | null = null;
let mic: Promise<MediaStream> | null = null;
let stream: MediaStream | null = null;
let microphoneReady = false;
let muteRequest = 0;
let mutePending = 0;
let muteChain: Promise<void> = Promise.resolve();
/** Call id the server has already marked us joined to (even before LiveKit connects), so leave() tells the server. */
let joinedOnServer: string | null = null;
/** Bumped by every prime and leave, so a join that was overtaken stops at its next step. */
let gen = 0;
/** Generation currently being joined or active, so duplicate join() calls for the same start return early. */
let joinGen = -1;
/** The native call and attempt this page is in (the iPhone app): the app's events for any other are dropped. */
let active: { callId: string; attempt: number } | null = null;
let sink: HTMLElement | null = null;
/** The shared screen coming in (one at a time: the stage shows the newest). */
let screenTrack: RemoteTrack | null = null;
/** The server's /leave still on its way, by call: a join of that call waits for it, so the server never takes an older
    leave after a newer join (Leave, then Join again from the Calendar at once). */
const leaving = new Map<string, Promise<void>>();

/** Tells the server I left `callId` (after `first`, when given), whether or not that reaches it. A leave still on its way
    for the same call stays in the barrier too: a join waits until every leave has settled, not just the newest. */
function tellLeft(callId: string, first?: Promise<unknown>): Promise<void> {
  const sent = first ? first.then(() => leaveCall(callId)) : leaveCall(callId);
  const settled = sent.catch(() => undefined);
  const prev = leaving.get(callId);
  const told: Promise<void> = (prev ? Promise.all([prev, settled]).then(() => undefined) : settled).finally(() => {
    if (leaving.get(callId) === told) leaving.delete(callId);
  });
  leaving.set(callId, told);
  return told;
}

export const callState = () => state;
export function useCall(): CallState {
  return useSyncExternalStore(
    (f) => {
      subs.add(f);
      return () => subs.delete(f);
    },
    () => state,
    () => IDLE,
  );
}
/** In it, or on the way in: the states a page should not hang up from under. */
export const isActive = (s: CallState) => s.phase === 'joining' || s.phase === 'live' || s.phase === 'reconnecting';

const savedMic = (): string | null => {
  try {
    return localStorage.getItem(MIC_KEY);
  } catch {
    return null;
  }
};

/** First thing in the press: a room, the microphone asked for, sound unlocked. */
export function prime(callId: string | null): number {
  if (callId && callId === state.callId && isActive(state)) return gen;
  // Joining another call hangs up this one, and the server hears it.
  const prevServer = joinedOnServer ?? (state.callId && (state.phase === 'live' || state.phase === 'reconnecting') ? state.callId : null);
  joinedOnServer = null;
  if (prevServer && prevServer !== callId) void tellLeft(prevServer);
  teardown();
  gen += 1;
  const g = gen;
  const n = native();
  if (n) {
    // The app asks for the microphone itself, before its own connect timer starts.
    if (prevServer || isActive(state)) void n.leave().catch(() => undefined);
    active = null;
    set({ ...IDLE, callId, phase: 'joining' });
    return g;
  }
  const make = (m: LiveKit): Room | null => {
    if (g !== gen) return null;
    const r = new m.Room({ adaptiveStream: false, dynacast: false });
    room = r;
    wire(r, m);
    void r.startAudio().catch(() => undefined);
    return r;
  };
  // in the press when LiveKit is here already; otherwise as soon as it arrives
  ready = lk ? Promise.resolve(make(lk)) : loadLiveKit().then(make, () => null);
  const deviceId = savedMic();
  const md = typeof navigator !== 'undefined' ? navigator.mediaDevices : undefined;
  // The browser cancels the call's own voice from the microphone (a phone's speaker is loud): without it Tico hears
  // itself, answers itself, and cuts itself off as if the person spoke.
  const audio: MediaTrackConstraints = { echoCancellation: true, noiseSuppression: true, autoGainControl: true, ...(deviceId ? { deviceId } : {}) };
  const requested = md?.getUserMedia ? md.getUserMedia({ audio }) : Promise.reject(new DOMException('No microphone', 'NotFoundError'));
  mic = requested;
  // If leave() or a newer prime() overtakes getUserMedia before it resolves, stop its tracks so the mic never leaks.
  // Granted while this start is still current, it is the call's stream at once: teardown() stops it even when the
  // start ends (sign-out, a failed LiveKit load) before join() reads it.
  void requested.then(
    (s) => {
      if (g !== gen) s.getTracks().forEach((t) => t.stop());
      else stream = s;
    },
    () => undefined,
  );
  set({ ...IDLE, callId, phase: 'joining', deviceId });
  return g;
}

/** A call started from a press has its id now: the page it opens on knows it is this one. */
export function claim(callId: string, attempt: number): boolean {
  if (attempt !== gen || !isActive(state)) return false;
  if (state.phase === 'joining' && !state.callId) set({ callId });
  return state.callId === callId;
}

/** After prime(): the server's token, the room, my microphone in it. */
export async function join(callId: string, g: number): Promise<void> {
  if (g !== gen || joinGen === g) return;
  joinGen = g;
  const n = native();
  if (n) return nativeJoin(n, callId, g);
  const m = mic;
  const r = ready ? await ready : null;
  if (g !== gen) return;
  if (!r || !m || !lk) {
    if (m) set({ callId, phase: 'lost' });
    gen += 1;
    teardown();
    return;
  }
  const { LocalAudioTrack, Track } = lk;
  set({ callId });
  let s: MediaStream;
  try {
    s = await m;
  } catch (e) {
    if (g !== gen) return;
    const name = e instanceof DOMException ? e.name : '';
    set({ phase: name === 'NotFoundError' || name === 'OverconstrainedError' ? 'no-mic' : 'mic-refused' });
    return teardown();
  }
  if (g !== gen) {
    s.getTracks().forEach((t) => t.stop());
    return;
  }
  stream = s;
  let serverId: string | null = null;
  const ownsRoom = () => g === gen && room === r;
  try {
    await leaving.get(callId);
    if (!ownsRoom()) return;
    const j = await joinCall(callId);
    if (g !== gen) {
      // Overtaken after the server marked us joined: tell it, unless a newer start is joining this same call.
      // That newer start owns the membership now, so its leave() tells the server.
      if (state.callId === callId && isActive(state)) joinedOnServer = callId;
      else void tellLeft(callId);
      return;
    }
    serverId = callId;
    joinedOnServer = serverId;
    if (!j.token || !j.url) throw new Error('no_token');
    await r.connect(j.url, j.token);
    if (!ownsRoom()) return void r.disconnect();
    const track = s.getAudioTracks()[0];
    if (track) {
      // LiveKit's wrapper owns both the track's enabled flag and the mute status sent to the room.
      const audio = new LocalAudioTrack(track, undefined, true);
      if (state.muted) await audio.mute();
      if (!ownsRoom()) return;
      await r.localParticipant.publishTrack(audio, { source: Track.Source.Microphone });
      // A press during publication can silence the input immediately. Sync LiveKit's mute status once published.
      while (ownsRoom() && audio.isMuted !== state.muted) {
        await (state.muted ? audio.mute() : audio.unmute());
      }
      if (!ownsRoom()) return;
      track.enabled = !state.muted;
    }
    microphoneReady = true;
    set({ phase: 'live', me: r.localParticipant.identity, startedAt: Date.now(), audioBlocked: !r.canPlaybackAudio, chat: chatOf(j.call) });
    people(r);
    void devices();
  } catch {
    if (g !== gen) return;
    serverId ??= joinedOnServer;
    joinedOnServer = null;
    set({ phase: 'lost', speaking: [], caption: null, sharing: false, screen: null, chat: null });
    teardown();
    if (serverId) void tellLeft(serverId);
  }
}

/** Hang up: out of the room, and the server told. */
export async function leave(attempt = gen): Promise<void> {
  if (attempt !== gen) return;
  const serverId = joinedOnServer ?? (state.callId && (state.phase === 'live' || state.phase === 'reconnecting') ? state.callId : null);
  joinedOnServer = null;
  gen += 1;
  teardown();
  const n = native();
  active = null;
  set({ phase: 'ended', speaking: [], caption: null, sharing: false, screen: null, chat: null });
  // The app hangs up first; the server's leave is on record at once, so a join that follows waits for it.
  const out = n ? n.leave().catch(() => undefined) : Promise.resolve();
  await (serverId ? tellLeft(serverId, out) : out);
}

/** Back to nothing: a page that showed an ended call is gone. */
export function forget(): void {
  if (!isActive(state)) giveUp();
}

/** Out of a call this window is not in (still joining, or gone wrong): back to Join at once, the call going on without
    me; the server told if it lists me, whether or not that reaches it. */
export function giveUp(): void {
  const serverId = joinedOnServer;
  joinedOnServer = null;
  gen += 1;
  teardown();
  const n = native();
  if (n && isActive(state)) void n.leave().catch(() => undefined);
  active = null;
  set(IDLE);
  if (serverId) void tellLeft(serverId);
}

/** The phone's lip and the bar: the other of what it is now. */
export const toggleMute = (): Promise<void> => setMuted(!state.muted);

export async function setMuted(on: boolean): Promise<void> {
  if (!isActive(state)) return;
  const r = room;
  const g = gen;
  const request = ++muteRequest;
  set({ muted: on });
  const n = native();
  if (n) {
    // The app's one mute writer (CallKit) takes it; a refusal puts the button back.
    await n.setMuted(on).catch(() => {
      if (g === gen && request === muteRequest) set({ muted: !on });
    });
    return;
  }
  if (g !== gen || room !== r || request !== muteRequest) return;
  if (!microphoneReady) {
    const track = stream?.getAudioTracks()[0];
    if (on && track) track.enabled = false;
    return;
  }
  const wait = mutePending > 0 ? muteChain : null;
  mutePending += 1;
  const run = (async () => {
    if (wait) await wait;
    if (g !== gen || room !== r || request !== muteRequest) return;
    try {
      await r?.localParticipant.setMicrophoneEnabled(!on);
    } catch {
      if (g === gen && room === r && request === muteRequest) set({ muted: !on });
    }
  })();
  muteChain = run;
  try {
    await run;
  } finally {
    if (g === gen && room === r) mutePending = Math.max(0, mutePending - 1);
  }
}

export async function pickDevice(id: string): Promise<void> {
  try {
    localStorage.setItem(MIC_KEY, id);
  } catch {
    // private window: the pick lasts this call
  }
  set({ deviceId: id });
  await room?.switchActiveDevice('audioinput', id).catch(() => undefined);
}

/** "Tap to hear": a press lets the browser play the call. */
export function hear(): void {
  void room?.startAudio().then(
    () => set({ audioBlocked: !room?.canPlaybackAudio }),
    () => undefined,
  );
}

const levels = new Map<string, () => number>();
/** A voice's level 0..1 now, for the Dot and the bars. The same function each time, so React keeps it. */
export function levelOf(identity: string): () => number {
  let f = levels.get(identity);
  if (!f) {
    f = () => {
      if (native()) return nativeLevels.get(identity) ?? 0;
      if (!room) return 0;
      const p = room.localParticipant.identity === identity ? room.localParticipant : room.getParticipantByIdentity(identity);
      return p?.audioLevel ?? 0;
    };
    levels.set(identity, f);
  }
  return f;
}

/** The agents' chat beside the page: a call with agents, unless it is Tico's own (Tico is the Dot). */
function chatOf(c: Call | undefined): string | null {
  if (!c?.bots.length || !c.thread_id) return null;
  return c.thread_id === queryClient.getQueryData(ticoRoomQuery.queryKey) ? null : `thread:${c.thread_id}`;
}

/** Start or stop sending my screen. False when the person said no in the browser's picker. */
export async function shareScreen(on: boolean): Promise<boolean> {
  const r = room;
  if (!r) return false;
  if (!on) {
    if (!state.sharing) return true;
    set({ sharing: false });
    await r.localParticipant.setScreenShareEnabled(false, { audio: false }).catch(() => undefined);
    return true;
  }
  try {
    await r.localParticipant.setScreenShareEnabled(true, { audio: false });
  } catch (e) {
    if (e instanceof DOMException && e.name === 'NotAllowedError') return false;
    throw e;
  }
  if (room !== r) {
    await r.localParticipant.setScreenShareEnabled(false, { audio: false }).catch(() => undefined);
    return false;
  }
  // Only now is the track out: the stage that shows it to me (attachScreen) finds it the moment it draws.
  set({ sharing: true });
  return true;
}

/** Draw the shared screen (mine while I share, else the one coming in) in a video element; gives back its undo. */
export function attachScreen(el: HTMLVideoElement): () => void {
  const t = state.sharing && lk ? room?.localParticipant.getTrackPublication(lk.Track.Source.ScreenShare)?.track : screenTrack;
  if (!t) return () => undefined;
  t.attach(el);
  return () => void t.detach(el);
}

export const setCaptions = (on: boolean): void => set({ captions: on });
export const hideChat = (): void => set({ chat: null });

async function devices(): Promise<void> {
  try {
    if (!lk) return;
    const list = await lk.Room.getLocalDevices('audioinput', false);
    set({ devices: list.filter((d) => d.deviceId).map((d, i) => ({ id: d.deviceId, label: d.label || `Microphone ${i + 1}` })) });
  } catch {
    // no list: the pick stays hidden
  }
}

function people(r: Room): void {
  const all = [...r.remoteParticipants.values()];
  const others = all.filter((p) => !p.identity.startsWith(VOICE_PREFIX));
  set({
    others: others.map((p) => p.identity),
    voice: all.find((p) => p.identity.startsWith(VOICE_PREFIX))?.identity ?? null,
    mutedIds: others.filter((p) => !p.isMicrophoneEnabled).map((p) => p.identity),
  });
}

function wire(r: Room, { DisconnectReason: Why, RoomEvent, Track }: LiveKit): void {
  const mine = () => room === r;
  // Someone came or went: the call's own view (who is in it, its agents) is read again; the room says so first.
  const onCome = () => {
    if (!mine()) return;
    people(r);
    if (state.callId) freshCall(state.callId);
  };
  const onTrackMute = (muted: boolean) => (pub?: { source?: unknown }, p?: Participant) => {
    if (!mine()) return;
    if (p === r.localParticipant && pub?.source === Track.Source.Microphone) {
      if (microphoneReady && mutePending === 0 && state.muted !== muted) set({ muted });
      return;
    }
    people(r);
  };
  r.on(RoomEvent.ParticipantConnected, onCome)
    .on(RoomEvent.ParticipantDisconnected, onCome)
    .on(RoomEvent.TrackMuted, onTrackMute(true))
    .on(RoomEvent.TrackUnmuted, onTrackMute(false))
    .on(RoomEvent.ActiveSpeakersChanged, (ps: Participant[]) => mine() && set({ speaking: ps.map((p) => p.identity) }))
    .on(RoomEvent.Reconnecting, () => mine() && set({ phase: 'reconnecting' }))
    .on(RoomEvent.Reconnected, () => mine() && set({ phase: 'live' }))
    .on(RoomEvent.Disconnected, (why?: DisconnectReason) => {
      if (!mine()) return;
      // The server closed the room: the call is over for everyone, not lost.
      const over = why === Why.ROOM_DELETED;
      // A plain drop (the network, the signal; no reason given): the server still lists me until I leave (Leave, Join
      // again or this page going). Any reason of the server's (the room closed, me joined in another window, taken out)
      // is its own: a leave from here would drop that other window.
      const dropped = why === undefined || [Why.UNKNOWN_REASON, Why.SIGNAL_CLOSE, Why.CONNECTION_TIMEOUT, Why.MEDIA_FAILURE, Why.STATE_MISMATCH].includes(why);
      if (!dropped) joinedOnServer = null;
      set({ phase: over ? 'ended' : 'lost', speaking: [], caption: null, sharing: false, screen: null, chat: null });
      teardown();
      if (over && state.callId) freshCall(state.callId);
    })
    .on(RoomEvent.AudioPlaybackStatusChanged, () => mine() && set({ audioBlocked: !r.canPlaybackAudio }))
    .on(RoomEvent.MediaDevicesChanged, () => mine() && void devices())
    .on(RoomEvent.TranscriptionReceived, (segs: TranscriptionSegment[], p?: Participant) => {
      const text = segs
        .map((s) => s.text)
        .join(' ')
        .trim();
      if (mine() && text) set({ caption: { who: p?.identity ?? '', text } });
    })
    .on(RoomEvent.TrackSubscribed, (t: RemoteTrack, _pub: unknown, p?: RemoteParticipant) => {
      if (!mine()) return;
      if (t.kind === Track.Kind.Video && t.source === Track.Source.ScreenShare) {
        screenTrack = t;
        set({ screen: p?.identity ?? '' });
        return;
      }
      if (t.kind !== Track.Kind.Audio) return;
      if (!sink) {
        sink = document.createElement('div');
        sink.hidden = true;
        document.body.append(sink);
      }
      sink.append(t.attach());
    })
    .on(RoomEvent.TrackUnsubscribed, (t: RemoteTrack) => {
      if (t === screenTrack) {
        screenTrack = null;
        if (mine()) set({ screen: null });
        return;
      }
      t.detach().forEach((el) => el.remove());
    })
    // The browser's own "Stop sharing": my screen leaves the stage too.
    .on(RoomEvent.LocalTrackUnpublished, (pub: LocalTrackPublication) => {
      if (!mine() || pub.source !== Track.Source.ScreenShare || !state.sharing) return;
      set({ sharing: false });
      const id = state.callId;
      const stage = id ? queryClient.getQueryData<Call>(callKeys.one(id))?.stage : null;
      if (id && stage?.kind === 'screen' && stage.by === state.me) void clearStage(id).catch(() => undefined);
    });
}

/* ---------------------------------------------------------------- the native engine (the iPhone app) */

/** Voice levels the app pushes, 0..1 by identity: read by levelOf, never put in the store (ten times a second). */
const nativeLevels = new Map<string, number>();
let offNative: (() => void) | null = null;
let wiredTo: TicoNativeCalls | null = null;
/** The page's attempt numbers, which only grow, across reloads too (the app may still hold an older page's call). */
let attempts = Date.now();
/** The highest attempt the app said had ended: a current() answer read before that news cannot bring it back. */
let endedAttempt = -1;

/** The app's call engine, listened to once: null in a browser and the desktop app. */
function native(): TicoNativeCalls | null {
  const n = nativeCalls();
  if (n && wiredTo !== n) {
    offNative?.();
    wiredTo = n;
    offNative = n.onState(onNative);
  }
  return n;
}

const PHASES: ReadonlySet<string> = new Set(['joining', 'live', 'reconnecting', 'lost', 'ended']);

/** The store's fields in what the app sent, and nothing else. */
function fromNative(s: NativeCallState): Partial<CallState> {
  const out: Partial<CallState> = {};
  if (s.phase && PHASES.has(s.phase)) out.phase = s.phase;
  if (typeof s.muted === 'boolean') out.muted = s.muted;
  if (s.me !== undefined) out.me = s.me;
  if (Array.isArray(s.others)) out.others = s.others;
  if (s.voice !== undefined) out.voice = s.voice;
  if (Array.isArray(s.speaking)) out.speaking = s.speaking;
  if (Array.isArray(s.mutedIds)) out.mutedIds = s.mutedIds;
  if (s.caption !== undefined) out.caption = s.caption;
  if (s.startedAt !== undefined) out.startedAt = s.startedAt;
  if (s.screen !== undefined) out.screen = s.screen;
  return out;
}

function onNative(patch: NativeCallPatch): void {
  if (patch.ended && typeof patch.attempt === 'number') endedAttempt = Math.max(endedAttempt, patch.attempt);
  // Only the call and attempt on screen: a late event of the call before (a switch) or of a superseded join is old news.
  if (!active || patch.callId !== active.callId || patch.attempt !== active.attempt) return;
  if (patch.levels) for (const [id, level] of Object.entries(patch.levels)) nativeLevels.set(id, level);
  if (!isActive(state)) return;
  if (patch.ended) {
    const cleanLocalEnd = patch.ended.reason === 'left' || patch.ended.reason === 'replaced';
    const serverId = cleanLocalEnd ? (joinedOnServer ?? state.callId) : null;
    // The server closed the room (byServer), or one of its own reasons ended me here (joined elsewhere, taken out): it
    // knows already, so Leave sends nothing. A local system hang-up ('left' / 'replaced') notifies the server now so
    // the participant isn't stranded on the roster. A plain drop ('dropped') leaves me listed until I leave.
    if (patch.ended.byServer || patch.ended.reason !== 'dropped') joinedOnServer = null;
    gen += 1;
    active = null;
    nativeLevels.clear();
    const endedCleanly = patch.ended.byServer || cleanLocalEnd;
    set({ phase: endedCleanly ? 'ended' : 'lost', speaking: [], caption: null, sharing: false, screen: null, chat: null });
    if (serverId) void tellLeft(serverId).finally(() => freshCall(serverId));
    else if (patch.ended.byServer && state.callId) freshCall(state.callId);
    return;
  }
  const next = fromNative(patch);
  // Levels alone (ten times a second) are read by levelOf, not drawn from the store: no one re-renders for them.
  if (!Object.keys(next).length) return;
  const before = state.others;
  set(next);
  if (next.others && next.others.join() !== before.join() && state.callId) freshCall(state.callId);
}

/** The app refused the microphone, or has none: the same screens as the web engine's. */
function micPhase(e: unknown): Phase | null {
  const why = typeof e === 'object' && e !== null ? ((e as { code?: unknown }).code ?? (e as { message?: unknown }).message) : e;
  return why === 'mic-refused' || why === 'no-mic' ? why : null;
}

async function nativeJoin(n: TicoNativeCalls, callId: string, g: number): Promise<void> {
  set({ callId });
  let serverId: string | null = null;
  try {
    await leaving.get(callId);
    if (g !== gen) return;
    const j = await joinCall(callId);
    if (g !== gen) {
      if (state.callId === callId && isActive(state)) joinedOnServer = callId;
      else void tellLeft(callId);
      return;
    }
    serverId = callId;
    joinedOnServer = callId;
    if (!j.token || !j.url) throw new Error('no_token');
    // The app keeps whom the call is for: a page loaded again takes it over only for that person (adoptNativeCall).
    const who = await queryClient.ensureQueryData(meQuery);
    if (g !== gen) return;
    attempts = Math.max(attempts, endedAttempt) + 1;
    const attempt = attempts;
    active = { callId, attempt };
    await n.join({ callId, url: j.url, token: j.token, title: j.call?.title ?? '', muted: state.muted, me: who.id, attempt });
    if (g !== gen) return;
    set({ phase: state.phase === 'joining' ? 'live' : state.phase, startedAt: state.startedAt ?? Date.now(), audioBlocked: false, chat: chatOf(j.call) });
  } catch (e) {
    if (g !== gen) return;
    serverId ??= joinedOnServer;
    joinedOnServer = null;
    gen += 1;
    active = null;
    set({ phase: micPhase(e) ?? 'lost' });
    void n.leave().catch(() => undefined);
    if (serverId) void tellLeft(serverId);
  }
}

/** A page loaded again while the app still holds this company's call (the system unloaded it, the phone was locked):
    the page takes the call over where it is, with no second join, and a later Leave still tells the server. Only the
    person it was joined for takes it: a call held for whoever was signed in before is hung up, never shown. */
export async function adoptNativeCall(actor: string): Promise<boolean> {
  const n = native();
  if (!n) return false;
  const g = gen;
  const now = await n.current().catch(() => null);
  if (!now || g !== gen || isActive(state)) return false;
  if ((now.me ?? now.state.me) !== actor) {
    void n.leave().catch(() => undefined);
    return false;
  }
  // The app said this attempt ended while its answer was on the way: the room is gone.
  if (now.attempt <= endedAttempt) return false;
  const held = { phase: 'live' as Phase, startedAt: Date.now(), ...fromNative(now.state) };
  if (!isActive({ ...state, ...held })) return false;
  joinedOnServer = now.callId;
  attempts = Math.max(attempts, now.attempt);
  active = { callId: now.callId, attempt: now.attempt };
  gen += 1;
  // Join from the Calendar for this call opens its page; it does not join it again.
  joinGen = gen;
  set({ ...IDLE, callId: now.callId, ...held, audioBlocked: false });
  return true;
}

/** Signed out with the app still in a call (the page came up signed out, or the session ended): it hangs up, so no
    call outlives its person into the next sign-in. */
async function dropNativeCall(): Promise<void> {
  const n = native();
  if (!n) return;
  const now = await n.current().catch(() => null);
  if (now && isActive({ ...state, phase: 'live', ...fromNative(now.state) })) await n.leave().catch(() => undefined);
}

/** The page's start in the iPhone app, once the server said who is signed in: their call is taken over, anyone
    else's (or any call at all, signed out) is hung up. */
export function resumeNative(actor: string | null): Promise<unknown> {
  return actor ? adoptNativeCall(actor) : dropNativeCall();
}

/** The call page is on screen: the app sends voice levels only while it is (a phone's battery). */
export function watchLevels(on: boolean): void {
  const n = native();
  if (!n) return;
  if (!on) nativeLevels.clear();
  n.watchLevels(on);
}

/** The app's audio route picker, in place of the browser's microphone list. */
export const showRoutes = (): void => native()?.showRoutes();

/** The shared screen in the app's own full-screen sheet. */
export const showScreen = (): void => native()?.showScreen();

function teardown(): void {
  const r = room;
  room = null;
  ready = null;
  mic = null;
  microphoneReady = false;
  mutePending = 0;
  muteChain = Promise.resolve();
  stream?.getTracks().forEach((t) => t.stop());
  stream = null;
  screenTrack = null;
  sink?.replaceChildren();
  levels.clear();
  if (r) {
    r.removeAllListeners?.();
    void r.disconnect();
  }
}

/** Who is signed in, asked of the server now (not a cached answer): null when no one is. */
async function verifiedActor(): Promise<string | null> {
  try {
    return (await queryClient.fetchQuery({ ...meQuery, staleTime: 0 })).id;
  } catch (e) {
    if ((e as { status?: unknown } | null)?.status === 401) return null;
    throw e;
  }
}

/** The page's start in the iPhone app. Offline, the server cannot say who is signed in: the call the app holds is taken
    over once the live stream is back, so its call screen and Leave come back with the network. */
export function resumeAtStart(): void {
  void verifiedActor().then(resumeNative, () => {
    const off = onConnectionStatus((s) => {
      if (s !== 'live') return;
      off();
      resumeAtStart();
    });
  });
}

if (typeof window !== 'undefined' && nativeCalls()) resumeAtStart();

// Signing out (401 session expiry) tears down any active call and live microphone immediately, and a call the app
// holds that this page never took over.
onConnectionStatus((s) => {
  if (s !== 'signed-out') return;
  if (isActive(state)) void leave();
  else void dropNativeCall();
});

// Closing the window hangs up; nothing asks first. Moving between pages does not (CallBar keeps the call). In the
// iPhone app the call is native code's: the system unloads a page while the phone is locked, and the call goes on.
if (typeof window !== 'undefined')
  window.addEventListener('pagehide', () => {
    if (native()) return;
    if (isActive(state) || room) void leave();
  });

/** Tests: start clean. */
export function resetCall(): void {
  joinedOnServer = null;
  joinGen = -1;
  gen += 1;
  teardown();
  offNative?.();
  offNative = null;
  wiredTo = null;
  active = null;
  endedAttempt = -1;
  leaving.clear();
  nativeLevels.clear();
  state = IDLE;
}
