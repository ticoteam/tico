import { useSyncExternalStore } from 'react';
import { adaptMe, type SignedIn } from '@/api/adapt';
import { ApiError, api, onApiReachable } from '@/api/client';
import type { GetMeResponse } from '@/api/schema';
import { clearHeld, connectionChanged } from '@/data/held';
import { keys } from '@/data/keys';
import { invalidateOnScreen, tabHidden } from '@/data/onScreen';
import { cancelQuietRefetch, refetchQuiet } from '@/data/optimistic';
import { queryClient } from '@/data/query-client';
import { desktop, inIosApp } from '@/desktop';
import { sawBuild } from '@/lib/build';
import { tabId } from '@/lib/tab';
import { dropFrame, push, setSink } from './frame';
import { installNotices } from './notices';
import { dispatch, installPatchers, refetchSoon, resetPatchState } from './patch';

// One EventSource for the whole app on GET /api/v2/events (backend/events.py). Frames are `id: <seq>`,
// `event: <topic>`, `data: {seq, actor, at, ...}`; control frames are `ready` (no id; it names the server's build for
// lib/build.ts), `cursor` and `reset` (with an id), `expired` (no id, `{}`), and a `: keepalive` comment. The server ends each stream after about 15 minutes;
// this reconnects from the newest change number it has seen, so nothing is missed, and backs off while it fails.

export const TOPICS = [
  'tasks',
  'messages',
  'runs',
  'bots',
  'needs',
  'threads',
  'meeting_items',
  'presence',
  'letters',
  'calendar',
  'setup',
  'screen',
] as const;
export type Topic = (typeof TOPICS)[number];
export type LiveStatus = 'live' | 'connecting' | 'offline' | 'signed-out';
export interface LiveEvent {
  seq?: number;
  actor?: string | null;
  at?: string;
  [field: string]: unknown;
}

/** What the stream asks for: its topics and the server's narrowing (20 values each at most). */
export interface StreamScope {
  topics: Topic[];
  conversation: string[];
  thread: string[];
  task: string[];
  party: string[];
  meeting: string[];
  place: string[];
}

const MAX_FILTER = 20; // backend/events.py MAX_FILTER
const FIRST_RETRY_MS = 250; // minimum wait before first reconnect after a drop or server end
const FIRST_RETRY_JITTER_MS = 1_500; // spreads tabs across ~1.5s on a server restart instead of lockstep
const RESET_JITTER_MS = 3_000; // spreads visible tabs' full-cache reloads after an SSE `reset`
const defaultRetryJitter = () => (import.meta.env.MODE === 'test' ? 0 : FIRST_RETRY_JITTER_MS);
const defaultResetJitter = () => (import.meta.env.MODE === 'test' ? 0 : RESET_JITTER_MS);
let retryJitterMs = defaultRetryJitter();
let resetJitterMs = defaultResetJitter();

/** Override reconnect/reset jitter windows in unit tests (production always uses FIRST_RETRY_JITTER_MS / RESET_JITTER_MS). */
export function setStreamJitterForTest(opts?: { firstRetryMs?: number; resetMs?: number }): void {
  retryJitterMs = opts?.firstRetryMs ?? defaultRetryJitter();
  resetJitterMs = opts?.resetMs ?? defaultResetJitter();
}
const BACKOFF_MS = [1000, 2000, 5000, 10_000]; // then 10 s steady (platforms.md 2.11), with jitter
const OFFLINE_AFTER_MS = 10_000; // under this a drop shows nothing (platforms.md 7)
// An EventSource that never emits 'ready' (a half-open HTTP/2 or WKWebView socket after sleep/network handoff)
// is torn down and retried after this while visible, so status never stalls at 'offline' with no retry timer.
const CONNECT_TIMEOUT_MS = 15_000;
// A tab hidden this long reconnects when shown: iOS drops streams silently. The reconnect resumes from the newest
// change seen, so the server replays what was missed (or says `reset`); the quiet areas are not read again for it, as
// they would not have been had the tab stayed in view (patch.ts reads what went stale while hidden as it shows).
const AWAY_MS = 30_000;
// The iPhone app freezes a page it does not show, and a warm company page may sit hidden for hours: its stream is
// closed after this, and opens again from the newest change seen as soon as it shows. Shown again sooner, it
// reconnects at once all the same, since a frozen page's socket may be dead with nothing to say so.
const IOS_HIDDEN_MS = 60_000;
// A hidden browser tab keeps its EventSource open across short tab switches, then suspends so background tabs do not
// hold open SSE connections or reconnect in a herd on restarts; showing the tab resumes cleanly from `after`.
const BROWSER_HIDDEN_MS = 150_000;
const RESTART_MS = 30; // several follows changing at once reconnect once

let scopeOf: () => StreamScope = () => ({
  topics: ['bots', 'needs', 'threads', 'calendar', 'setup', 'screen'],
  conversation: [],
  thread: [],
  task: [],
  party: [],
  meeting: [],
  place: [],
});

let started = false;
let es: EventSource | null = null;
let after: number | null = null; // the newest change number seen: where a reconnect resumes
let delivered = false; // a topic event reached the cache since start
let tries = 0;
let openedAt = 0;
let hiddenAt = 0;
let wasDown = false; // read quiet areas again once the stream is back
let heldRestart = false; // the follows changed before the first stream said where it starts: reconnect from there
let retryTimer: ReturnType<typeof setTimeout> | undefined;
let restartTimer: ReturnType<typeof setTimeout> | undefined;
let offlineTimer: ReturnType<typeof setTimeout> | undefined;
let hiddenTimer: ReturnType<typeof setTimeout> | undefined;
let connectTimer: ReturnType<typeof setTimeout> | undefined;
let resetTimer: ReturnType<typeof setTimeout> | undefined;
let stopReachable: (() => void) | undefined;
let probesInFlight = 0;
let liveConfirmed = false;

// ---------------------------------------------------------------- status

let status: LiveStatus = 'connecting';
const statusListeners = new Set<(s: LiveStatus) => void>();

function setStatus(next: LiveStatus): void {
  if (next === status) return;
  status = next;
  if (next === 'offline' || next === 'signed-out') wasDown = true;
  connectionChanged(next);
  for (const fn of [...statusListeners]) fn(next);
}

export const liveStatus = (): LiveStatus => status;

export function onLiveStatus(fn: (s: LiveStatus) => void): () => void {
  statusListeners.add(fn);
  return () => void statusListeners.delete(fn);
}

export function useLiveStatus(): LiveStatus {
  return useSyncExternalStore(onLiveStatus, liveStatus, liveStatus);
}

const againListeners = new Set<() => void>();

/** `fn` each time a stream is ready after not being live, or after a gap the status never showed (back from sleep or
    the browser's page cache, where it stays 'live' across the reconnect). Returns the unsubscribe. */
export function onLiveAgain(fn: () => void): () => void {
  againListeners.add(fn);
  return () => void againListeners.delete(fn);
}

// ---------------------------------------------------------------- connecting

export function setScopeSource(fn: () => StreamScope): void {
  scopeOf = fn;
}

function url(): string {
  const s = scopeOf();
  // `client`: this tab's id (architecture.md 5).
  const q = new URLSearchParams({ topics: s.topics.join(','), needs: 'changes', output: 'compact', client: tabId() });
  if (after != null) q.set('after', String(after));
  // Past the server's cap a pair is left out: the stream then sends more (every readable row), never less.
  const pair = (a: 'conversation' | 'task', b: 'thread' | 'party') => {
    if (s[a].length > MAX_FILTER || s[b].length > MAX_FILTER) return;
    if (s[a].length) q.set(a, s[a].join(','));
    if (s[b].length) q.set(b, s[b].join(','));
  };
  pair('conversation', 'thread');
  pair('task', 'party');
  if (s.meeting.length && s.meeting.length <= MAX_FILTER) q.set('meeting', s.meeting.join(','));
  if (s.place.length && s.place.length <= MAX_FILTER) q.set('place', s.place.join(','));
  return `/api/v2/events?${q}`;
}

function parse(e: Event): LiveEvent | null {
  try {
    const d: unknown = JSON.parse(String((e as MessageEvent).data));
    return d && typeof d === 'object' ? (d as LiveEvent) : null;
  } catch {
    return null;
  }
}

function seqOf(d: LiveEvent | null): number | null {
  const n = Number(d?.seq);
  return d?.seq != null && Number.isFinite(n) ? n : null;
}

function advance(seq: number | null): void {
  if (seq != null && (after == null || seq > after)) after = seq;
}

function clearConnect(): void {
  clearTimeout(connectTimer);
  connectTimer = undefined;
}

function handleFailure(source: EventSource): void {
  if (es !== source) return;
  const lived = Date.now() - openedAt;
  down(source);
  if (lived > 20_000) tries = 0;
  const wait =
    tries === 0
      ? FIRST_RETRY_MS + Math.round(Math.random() * retryJitterMs)
      : jitter(BACKOFF_MS[Math.min(tries - 1, BACKOFF_MS.length - 1)] as number);
  // A second failure in a row with the network up may be a sign-out: EventSource cannot say 401.
  if (tries++ > 0 && navigator.onLine !== false) void probe(false);
  clearTimeout(retryTimer);
  retryTimer = setTimeout(connect, wait);
}

function connect(): void {
  clearTimeout(retryTimer);
  clearTimeout(restartTimer);
  clearConnect();
  heldRestart = false; // this stream asks for the follows as they are now
  if (!started || status === 'signed-out') return;
  es?.close();
  const source = new EventSource(url());
  es = source;
  openedAt = Date.now();
  liveConfirmed = false;
  const mine = () => es === source;
  // Until the stream is confirmed live (a resumed one waits on who is signed in), what it says is held, in order, and
  // applied once it is: never into the last person's cache under someone else's cookie. A stream that ends first
  // drops it, and `after` has not moved, so the next one replays it.
  const held: (() => void)[] = [];
  const hold = (fn: () => void) => (liveConfirmed ? fn() : void held.push(fn));
  const confirmed = () => {
    isLive();
    for (const fn of held.splice(0)) fn();
  };
  if (document.visibilityState !== 'hidden') {
    clearTimeout(connectTimer);
    connectTimer = setTimeout(function onConnectTimeout() {
      connectTimer = undefined;
      if (mine() && !liveConfirmed && document.visibilityState !== 'hidden') handleFailure(source);
    }, CONNECT_TIMEOUT_MS);
  }

  source.addEventListener('ready', (e) => {
    if (!mine()) return;
    const d = parse(e);
    sawBuild(d?.build);
    if (after == null) {
      // A first stream starts from now and reads nothing again: the page's reads went out with it, and reading a
      // board's whole list twice cost more than the rare change between the two (a reconnect after a gap still reads
      // the quiet areas again, isLive). Follows that changed while it opened reconnect from its number, so the
      // stream runs on without a gap.
      after = seqOf(d);
      confirmed();
      // The chart alone is read once more: it is kept for minutes and names no change number, so an order saved or an
      // agent resumed between its read and this stream would stay wrong on screen. Unchanged, it is a 304.
      if (queryClient.getQueryState(keys.directory())) refetchSoon(keys.directory(), true);
      if (heldRestart) {
        heldRestart = false;
        // A ready with no change number may come twice: one held restart, never two.
        clearTimeout(restartTimer);
        restartTimer = setTimeout(connect, RESTART_MS);
      }
      return;
    }
    // A resumed stream keeps its own number, and the server replays from it. The cookie may be someone else's by
    // now (another tab signed in): ask who it is before held changes go out under it.
    void probe(false).then((same) => {
      if (same && mine()) confirmed();
      else held.length = 0;
    });
  });
  source.addEventListener('cursor', (e) => {
    if (!mine()) return;
    const seq = seqOf(parse(e));
    hold(() => advance(seq));
  });
  source.addEventListener('reset', (e) => {
    if (!mine()) return;
    const seq = seqOf(parse(e));
    hold(() => applyReset(seq));
  });
  source.addEventListener('expired', () => {
    if (!mine()) return;
    down(source);
    void probe(true);
  });
  for (const topic of TOPICS)
    source.addEventListener(topic, (e) => {
      if (!mine()) return;
      const d = parse(e);
      if (d) hold(() => applyTopic(topic, d));
    });
  source.onerror = () => handleFailure(source);
}

/** Further behind than the server keeps: what is queued is older than what a read in full will bring. */
function applyReset(seq: number | null): void {
  after = seq ?? after;
  dropFrame();
  // A hidden tab defers all reads until shown (data/onScreen.ts); visible tabs mark stale immediately and
  // stagger the full-cache refetch with jitter so open tabs do not stampede the server together.
  const delay = tabHidden() ? 0 : Math.round(Math.random() * resetJitterMs);
  if (delay === 0) {
    clearTimeout(resetTimer);
    resetTimer = undefined;
    invalidateOnScreen({}, { cancelRefetch: false });
  } else {
    void queryClient.invalidateQueries({ refetchType: 'none' });
    clearTimeout(resetTimer);
    resetTimer = setTimeout(() => {
      resetTimer = undefined;
      if (!started || status === 'signed-out') return;
      invalidateOnScreen({}, { cancelRefetch: false });
    }, delay);
  }
  dispatch('reset', [{ seq: after }]);
}

function applyTopic(topic: Topic, d: LiveEvent): void {
  // Frames without a seq (a followed task's access loss) are never replays. A seq at or below the newest
  // seen is one already applied: a replay after a reconnect, so it is dropped.
  const seq = seqOf(d);
  if (seq != null) {
    if (after != null && seq <= after) return;
    after = seq;
  }
  delivered = true;
  push(topic, d);
}

function isLive(): void {
  liveConfirmed = true;
  clearConnect();
  clearOffline();
  const again = status !== 'live' || wasDown;
  setStatus('live');
  if (wasDown) {
    wasDown = false;
    refetchQuiet();
  }
  if (again) for (const fn of [...againListeners]) fn();
}

const jitter = (ms: number) => Math.round(ms * (0.8 + Math.random() * 0.4));

function down(source: EventSource): void {
  clearConnect();
  source.close();
  if (es === source) {
    es = null;
    liveConfirmed = false;
  }
  if (status === 'signed-out') return;
  if (navigator.onLine === false) return setStatus('offline');
  if (status === 'live') setStatus('connecting');
  armOffline();
}

/** Offline once not live for OFFLINE_AFTER_MS, counted from the first failure: failing retries do not push it back. */
function armOffline(): void {
  if (status !== 'connecting' || offlineTimer !== undefined) return;
  // Nothing is pending after the return above; the clear keeps a later edit from leaving two.
  clearTimeout(offlineTimer);
  offlineTimer = setTimeout(() => {
    offlineTimer = undefined;
    if (status === 'connecting') setStatus('offline');
  }, OFFLINE_AFTER_MS);
}

function clearOffline(): void {
  clearTimeout(offlineTimer);
  offlineTimer = undefined;
}

/**
 * Ask the server who is signed in. A 401 signs the app out; someone other than the person on screen (another tab
 * signed in as them) starts the app again as that person. True when it is still the same person, or the server
 * could not say.
 */
async function probe(reconnect: boolean): Promise<boolean> {
  let who: SignedIn | null = null;
  let refused: ApiError | null = null;
  probesInFlight += 1;
  try {
    who = adaptMe(await api.get<GetMeResponse>('/api/v2/me', { once: true }));
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) refused = err;
  } finally {
    probesInFlight = Math.max(0, probesInFlight - 1);
  }
  if (!started || status === 'signed-out') return false;
  if (refused) {
    signedOut(refused);
    return false;
  }
  const shown = queryClient.getQueryData<SignedIn>(keys.me());
  if (who && shown && who.id !== shown.id) {
    switched();
    return false;
  }
  // Still signed in (another tab signed in again after `expired`): reconnect after a pause.
  // offline, the browser's online event reconnects instead
  if (reconnect && !es && navigator.onLine !== false) {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(connect, jitter(BACKOFF_MS[BACKOFF_MS.length - 1] as number));
  }
  return true;
}

function halt(): void {
  clearTimeout(retryTimer);
  clearTimeout(restartTimer);
  clearTimeout(hiddenTimer);
  clearTimeout(resetTimer);
  resetTimer = undefined;
  clearConnect();
  clearOffline();
  cancelQuietRefetch();
  retryJitterMs = defaultRetryJitter();
  resetJitterMs = defaultResetJitter();
  es?.close();
  es = null;
  liveConfirmed = false;
}

/**
 * Signed out: held changes are dropped, everything read as the person goes, and the person's own read takes the
 * 401, which is how the root decides to show its signed-out card (features/start/gate.ts).
 */
function signedOut(error: ApiError): void {
  halt();
  // Nothing of the last person's flushes after this or carries into a later sign-in: queued frames, the patchers'
  // memory, and where the stream was.
  dropFrame();
  resetPatchState();
  after = null;
  delivered = false;
  tries = 0;
  heldRestart = false;
  setStatus('signed-out');
  clearHeld();
  queryClient.removeQueries({ predicate: (q) => q.queryKey[0] !== keys.me()[0] });
  queryClient.getQueryCache().find({ queryKey: keys.me(), exact: true })?.setState({ status: 'error', error, data: undefined, fetchStatus: 'idle' });
}

/** Someone else is signed in now: nothing of the last person's goes out, and the app opens again as the new one. */
function switched(): void {
  halt();
  clearHeld();
  location.reload();
}

/** Reconnect now, from where the stream was (back from sleep, the network, the browser's page cache). */
function wake(): void {
  if (!started || status === 'signed-out') return;
  tries = 0;
  connect();
}

/** A hidden iPhone page's stream closes, keeping where it was: restartLive and liveFrom then wait for it to open again. */
function suspend(): void {
  hiddenTimer = undefined;
  if (!started || status !== 'live' || !es || document.visibilityState !== 'hidden') return;
  clearTimeout(restartTimer);
  es.close();
  es = null;
  liveConfirmed = false;
}

const WAKE_COALESCE_MS = 1_500;

function onVisibility(): void {
  const hiddenDelay = inIosApp() ? IOS_HIDDEN_MS : !desktop() ? BROWSER_HIDDEN_MS : 0;
  clearTimeout(hiddenTimer);
  hiddenTimer = document.visibilityState === 'hidden' && hiddenDelay ? setTimeout(suspend, hiddenDelay) : undefined;
  if (document.visibilityState === 'hidden') {
    hiddenAt = Date.now();
    return;
  }
  const away = hiddenAt ? Date.now() - hiddenAt : 0;
  hiddenAt = 0;
  // Electron keeps TCP sockets alive across hidden windows/tabs and explicitly sends `tico:wake-force` on OS sleep
  // resume, so Desktop does not need to tear down a live confirmed stream after 30s hidden; iOS and browsers do.
  const awayReconnect = inIosApp() ? away > 0 : !desktop() && away > AWAY_MS;
  if (status !== 'live' || !es || !liveConfirmed || awayReconnect) wakeIfStale();
}
const onPageShow = (e: PageTransitionEvent) => {
  if (e.persisted) {
    wasDown = true;
    wake();
  }
};
const onOffline = () => {
  if (!started || status === 'signed-out') return;
  // A retry or restart already waiting would open a stream while offline; online, focus or a read that lands reconnects
  // instead.
  clearTimeout(retryTimer);
  clearTimeout(restartTimer);
  clearConnect();
  es?.close();
  es = null;
  liveConfirmed = false;
  setStatus('offline');
};
const onFocus = () => {
  if (started && status !== 'signed-out' && (status === 'offline' || !es)) wake();
};
const onNativeWake = () => {
  if (started && status !== 'signed-out' && (status !== 'live' || !es || !liveConfirmed || inIosApp())) wakeIfStale();
};
const onForcedWake = () => {
  if (started && status !== 'signed-out') wake();
};
const onReachable = () => {
  if (!started || status !== 'offline' || probesInFlight > 0 || es) return;
  wake();
};

/** Coalesce rapid non-forced wakes (e.g., iOS visibilitychange + tico:wake) while a fresh stream is already open. */
function wakeIfStale(): void {
  if (es && Date.now() - openedAt < WAKE_COALESCE_MS) {
    if (!liveConfirmed && document.visibilityState !== 'hidden' && connectTimer === undefined) {
      const source = es;
      clearTimeout(connectTimer);
      connectTimer = setTimeout(function onConnectTimeout() {
        connectTimer = undefined;
        if (es === source && !liveConfirmed && document.visibilityState !== 'hidden') handleFailure(source);
      }, CONNECT_TIMEOUT_MS);
    }
    return;
  }
  wake();
}

// ---------------------------------------------------------------- the API

/** Open the stream (once; again after stopLive or a sign-out). */
export function startLive(): void {
  if (started) {
    if (status === 'signed-out') {
      setStatus('connecting');
      armOffline();
      connect();
    }
    return;
  }
  started = true;
  hiddenAt = document.visibilityState === 'hidden' ? Date.now() : 0;
  setStatus('connecting');
  installPatchers();
  installNotices();
  setSink(dispatch);
  document.addEventListener('visibilitychange', onVisibility);
  window.addEventListener('pageshow', onPageShow);
  window.addEventListener('online', wake);
  window.addEventListener('offline', onOffline);
  window.addEventListener('focus', onFocus);
  window.addEventListener('tico:wake', onNativeWake);
  window.addEventListener('tico:wake-force', onForcedWake);
  stopReachable = onApiReachable(onReachable);
  armOffline();
  connect();
}

/** Close the stream and forget where it was (sign-out, tests). */
export function stopLive(): void {
  started = false;
  clearTimeout(retryTimer);
  clearTimeout(restartTimer);
  clearTimeout(hiddenTimer);
  hiddenTimer = undefined;
  clearTimeout(resetTimer);
  resetTimer = undefined;
  clearConnect();
  clearOffline();
  cancelQuietRefetch();
  retryJitterMs = defaultRetryJitter();
  resetJitterMs = defaultResetJitter();
  stopReachable?.();
  stopReachable = undefined;
  es?.close();
  es = null;
  after = null;
  delivered = false;
  tries = 0;
  hiddenAt = 0;
  wasDown = false;
  heldRestart = false;
  probesInFlight = 0;
  liveConfirmed = false;
  dropFrame();
  resetPatchState();
  document.removeEventListener('visibilitychange', onVisibility);
  window.removeEventListener('pageshow', onPageShow);
  window.removeEventListener('online', wake);
  window.removeEventListener('offline', onOffline);
  window.removeEventListener('focus', onFocus);
  window.removeEventListener('tico:wake', onNativeWake);
  window.removeEventListener('tico:wake-force', onForcedWake);
  setStatus('connecting');
  wasDown = false;
}

/** The follows changed: reconnect once, from where the stream was, with the new narrowing. */
export function restartLive(): void {
  if (!started || status === 'signed-out' || !es) return; // a stream waiting to retry opens with the new scope
  // Before the first stream says where it starts, a new one would start from a later "now" and leave a gap; it
  // reconnects from that number once it comes (and the first stream does not open and close two or three times).
  if (after == null) {
    heldRestart = true;
    return;
  }
  clearTimeout(restartTimer);
  restartTimer = setTimeout(connect, RESTART_MS);
}

/**
 * A first read answered as of change `seq` (a list's cursor, the rail's seq). Until the stream has delivered its
 * first event, it starts from the oldest such number, so nothing between the read and the stream is lost.
 */
export function liveFrom(seq: number): void {
  if (delivered || !Number.isFinite(seq) || (after != null && seq >= after)) return;
  after = seq;
  if (es) restartLive();
}
