import { useSyncExternalStore } from 'react';
import { forgetTagged } from '@/api/client';

// Changes made while offline wait here, in memory only, and are sent in order once the stream is live again
// (platforms.md 7; architecture.md 4 keeps them out of storage). What may be held is the caller's call through
// write()'s `offline` option:
//   held:    a chat message, task field edits (title, description, assignee, stage, due date), comments,
//            marking read, files of 10MB or less;
//   refused: approvals and anything that spends money or acts outside Tico (approve, deny, run an agent, send
//            email, payments, invites, rights), deletes, sign-in changes, calls, files over 10MB.
// A reload while something is held asks first (the browser's leave prompt); nothing survives it.

export type HeldCount = number;
export type ConnectionStatus = 'live' | 'connecting' | 'offline' | 'signed-out';

interface Item {
  send: () => Promise<unknown>;
  resolve: (value: unknown) => void;
  reject: (err: unknown) => void;
}

const RETRY_MS = [1000, 2000, 5000, 10_000];

const items: Item[] = [];
const listeners = new Set<() => void>();
const statusListeners = new Set<(status: ConnectionStatus) => void>();
let flushing = false;
let flushGen = 0;
let prompting = false;
let offline = false;
let live = false;
let retryTimer: ReturnType<typeof setTimeout> | undefined;
let retryStep = 0;
// One count per signed-in session: a sign-out (clearHeld, or the stream's 'signed-out') moves it on, and never back.
// A write started under an older count finds the cache cleared under it (data/optimistic.ts) and leaves it alone.
let epoch = 0;

/** The current session's number: it only grows, by one at each sign-out. */
export const sessionEpoch = (): number => epoch;

function cancelRetry(): void {
  if (retryTimer !== undefined) {
    clearTimeout(retryTimer);
    retryTimer = undefined;
  }
}

function scheduleRetry(): void {
  if (retryTimer !== undefined || flushing || !items.length || !live || navigator.onLine === false) return;
  const wait = RETRY_MS[Math.min(retryStep, RETRY_MS.length - 1)] as number;
  retryStep = Math.min(retryStep + 1, RETRY_MS.length - 1);
  retryTimer = setTimeout(() => {
    retryTimer = undefined;
    void flushHeld();
  }, wait);
}

/** A send that never reached the server (fetch's TypeError, or an API error marked as network). */
export const isNetworkError = (err: unknown): boolean =>
  err instanceof TypeError ||
  (typeof err === 'object' && err !== null && ((err as { network?: unknown }).network === true || (err as { status?: unknown }).status === 0));

/** Subscribe to connection status transitions reported by live/stream.ts. */
export function onConnectionStatus(fn: (status: ConnectionStatus) => void): () => void {
  statusListeners.add(fn);
  return () => void statusListeners.delete(fn);
}

/**
 * The stream's word on the connection (live/stream.ts calls this; data/ sits below the stream and does not ask it).
 * Offline, holdable changes wait; back to live, what waits is sent.
 */
export function connectionChanged(status: ConnectionStatus): void {
  offline = status === 'offline';
  live = status === 'live';
  if (status === 'signed-out') {
    epoch++;
    forgetTagged();
  }
  if (status !== 'live') {
    cancelRetry();
    retryStep = 0;
  }
  for (const fn of [...statusListeners]) fn(status);
  if (status === 'live') {
    cancelRetry();
    retryStep = 0;
    void flushHeld();
  }
}

/** Offline by the stream, or by the browser (which can say online on dead Wi-Fi, never the reverse). */
export const isOffline = (): boolean => offline || navigator.onLine === false;

/** True when a holdable write must queue behind offline state, pending held items, or an active flush to preserve FIFO order. */
export const shouldHold = (): boolean => isOffline() || items.length > 0 || flushing;

function changed(): void {
  // Only while something is held: a beforeunload listener can keep a page out of the browser's back cache.
  if (items.length && !prompting) window.addEventListener('beforeunload', leavePrompt);
  else if (!items.length && prompting) window.removeEventListener('beforeunload', leavePrompt);
  prompting = items.length > 0;
  for (const fn of [...listeners]) fn();
}

function leavePrompt(e: BeforeUnloadEvent): void {
  e.preventDefault();
}

/** Hold `send` until the connection is back; the promise settles with its answer then. */
export function hold<T>(send: () => Promise<T>): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    items.push({ send, resolve: resolve as (v: unknown) => void, reject });
    changed();
    if (live && navigator.onLine !== false) scheduleRetry();
  });
}

/** Send what is held, one at a time, in order. A network failure stops it; the rest waits for the next return. */
export async function flushHeld(): Promise<void> {
  if (flushing) return;
  cancelRetry();
  flushing = true;
  const gen = flushGen;
  try {
    while (items.length && flushGen === gen) {
      const item = items[0] as Item;
      try {
        item.resolve(await item.send());
        retryStep = 0;
      } catch (err) {
        if (flushGen !== gen) return;
        if (isNetworkError(err)) return;
        item.reject(err); // refused (a task moved, rights changed): write() reverts it and the row says so
      }
      if (flushGen !== gen) return;
      if (items[0] === item) {
        items.shift();
        changed();
      }
    }
  } finally {
    // clearHeld() released the barrier for this generation already; a newer flush may hold it now.
    if (flushGen === gen) {
      flushing = false;
      if (items.length && live && navigator.onLine !== false) scheduleRetry();
    }
  }
}

export const heldCount = (): HeldCount => items.length;

const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => void listeners.delete(fn);
};

/** How many changes are held: the offline bar says "Offline · reconnecting · 2 changes to send" (kit/OfflineBar). */
export function useHeldCount(): HeldCount {
  return useSyncExternalStore(subscribe, heldCount, heldCount);
}

/** Sign-out and tests: drop what is held. Each one's write() reverts. */
export function clearHeld(): void {
  epoch++;
  forgetTagged();
  flushGen++;
  // A send of the dropped generation may never answer: it no longer holds back new writes or a new flush.
  flushing = false;
  offline = false;
  live = false;
  cancelRetry();
  retryStep = 0;
  const dropped = items.splice(0);
  changed();
  for (const item of dropped) item.reject(new Error('Signed out before it was sent'));
}
