import { hashKey, type QueryKey } from '@tanstack/react-query';
import { newId } from '@/lib/ids';
import { hold, isNetworkError, isOffline, onConnectionStatus, sessionEpoch, shouldHold } from './held';
import { invalidateOnScreen, tabHidden } from './onScreen';
import { queryClient } from './query-client';

export { isNetworkError };

/** Tapping a control that cannot wait for the connection: the control says "Needs a connection". */
export class NeedsConnection extends Error {
  constructor() {
    super('Needs a connection');
    this.name = 'NeedsConnection';
  }
}

/* eslint-disable @typescript-eslint/no-explicit-any -- each key holds its own shape; the caller's functions know it */
export interface Write<T> {
  /** The query, or queries, the change shows in. */
  key: QueryKey | QueryKey[];
  /** What each key shows at once. */
  optimistic: (current: any) => any;
  /** Send it. Pass `idempotencyKey` to the API so a resend after a drop lands once. */
  send: (idempotencyKey: string) => Promise<T>;
  /**
   * Put the server's answer in place of what was shown (swap a pending `tmp:` row for the real one). The stream's
   * echo of the same row may already be there: replace by id, so a row never shows twice.
   */
  settle?: (current: any, answer: T) => any;
  /** Take just this change back out. Without it, the key is put back if nothing else changed it, else read again. */
  revert?: (current: any, error: unknown) => any;
  /** While offline: hold it and send on return, or refuse it (the default; platforms.md 7 says which is which). */
  offline?: 'hold' | 'refuse';
  /**
   * Show the change only once the server has taken it: for a change that takes away what the person pressed (a remove,
   * a dismiss, a decision that takes its row out of the list). The row and its control stay, busy, until the answer,
   * and a refusal is said beside them rather than in a row that has gone.
   */
  wait?: boolean;
  /** The Idempotency-Key to send it with: the same one again for a resend of the same thing after an answer that never
      came (a form's Create pressed again), so the server does it once. A fresh one when left out. */
  idempotencyKey?: string;
}
/* eslint-enable @typescript-eslint/no-explicit-any */

const conflict = (err: unknown) => typeof err === 'object' && err !== null && (err as { status?: unknown }).status === 409;

const keysOf = (key: QueryKey | QueryKey[]): QueryKey[] =>
  Array.isArray(key[0]) ? (key as QueryKey[]) : [key as QueryKey];

// ---------------------------------------------------------------- areas with no live topic

/** How old a quiet area's read may be when a page opens: every key under a quiet root has it as its staleTime. */
export const QUIET_STALE_MS = 60_000;
const quiet = new Set<string>();

/**
 * Mark a key root as having no live topic (goals, budgets, finance, records: README). Its keys are read
 * again after the person's own writes (below), when the stream is back after being down (live/stream.ts), and on
 * page open when older than `staleTime` (QUIET_STALE_MS unless a live signal of its own keeps it current). Nothing
 * polls. A query's own staleTime still wins (a version never changes: Infinity).
 */
export function quietRoot(root: string, staleTime = QUIET_STALE_MS): void {
  quiet.add(root);
  queryClient.setQueryDefaults([root], { staleTime });
}

export const isQuiet = (key: QueryKey): boolean => typeof key[0] === 'string' && quiet.has(key[0]);

/** Maximum stagger across quiet roots when the stream returns after an outage, so every open tab does not hit
    every quiet endpoint in the same millisecond. */
export const QUIET_JITTER_MS = 3_000;
const quietTimers = new Set<ReturnType<typeof setTimeout>>();

/** Cancel any staggered quiet-root invalidations still waiting to fire (sign-out, stopLive, tests). */
export function cancelQuietRefetch(): void {
  for (const t of quietTimers) clearTimeout(t);
  quietTimers.clear();
}

onConnectionStatus((s) => {
  if (s === 'signed-out') cancelQuietRefetch();
});

/** Read the quiet areas on screen again (the stream is back), deferring while hidden and staggering roots when visible. */
export function refetchQuiet(maxJitterMs = import.meta.env.MODE === 'test' ? 0 : QUIET_JITTER_MS): void {
  cancelQuietRefetch();
  if (tabHidden() || maxJitterMs <= 0) {
    for (const root of quiet) invalidateOnScreen({ queryKey: [root], refetchType: 'active' }, { cancelRefetch: false });
    return;
  }
  const epoch = sessionEpoch();
  for (const root of quiet) {
    const delay = Math.round(Math.random() * maxJitterMs);
    if (delay === 0) {
      invalidateOnScreen({ queryKey: [root], refetchType: 'active' }, { cancelRefetch: false });
      continue;
    }
    const timer = setTimeout(() => {
      quietTimers.delete(timer);
      if (sessionEpoch() !== epoch) return;
      invalidateOnScreen({ queryKey: [root], refetchType: 'active' }, { cancelRefetch: false });
    }, delay);
    quietTimers.add(timer);
  }
}

interface PendingEntry {
  tainted: boolean;
}
const activeWrites = new Map<string, PendingEntry[]>();

function finishEntry(keyHash: string, entry: PendingEntry, failed: boolean): void {
  const list = activeWrites.get(keyHash);
  if (!list) return;
  const idx = list.indexOf(entry);
  if (idx < 0) return;
  if (failed) {
    for (let i = idx + 1; i < list.length; i++) list[i]!.tainted = true;
  }
  list.splice(idx, 1);
  if (!list.length) activeWrites.delete(keyHash);
}

/**
 * Show a change first, send it after, and take it back if the server refuses it (with `wait`, show it once the server
 * has taken it). Offline, a held change stays on screen and is sent when the stream is back; a refused one throws
 * NeedsConnection and shows nothing. Resolves with the server's answer; rejects with its refusal, after reverting.
 */
export async function write<T>(w: Write<T>): Promise<T> {
  const holdable = w.offline === 'hold';
  if (isOffline() && !holdable) {
    if (typeof window !== 'undefined' && navigator.onLine !== false) window.dispatchEvent(new Event('tico:wake'));
    throw new NeedsConnection();
  }
  const keys = keysOf(w.key);
  const idem = w.idempotencyKey ?? newId();
  // The session this write belongs to: after a sign-out its answer, or its refusal, touches no cache (the cleared one
  // now belongs to whoever signs in next).
  const epoch = sessionEpoch();
  const show = (queryKey: QueryKey) => {
    // A read in flight would land over the change: cancel it (the stream or a later read brings it back).
    void queryClient.cancelQueries({ queryKey });
    const before = queryClient.getQueryData(queryKey);
    const after = queryClient.setQueryData(queryKey, w.optimistic);
    const keyHash = hashKey(queryKey);
    const entry: PendingEntry = { tainted: false };
    if (!w.wait) {
      const list = activeWrites.get(keyHash);
      if (list) list.push(entry);
      else activeWrites.set(keyHash, [entry]);
    }
    return { queryKey, keyHash, before, after, entry };
  };
  const shown = w.wait ? [] : keys.map(show);
  const send = () => w.send(idem);
  let answer: T;
  try {
    answer = await (holdable && shouldHold() ? hold(send) : send().catch((err: unknown) => (holdable && isNetworkError(err) && sessionEpoch() === epoch ? hold(send) : Promise.reject(err))));
  } catch (err) {
    if (sessionEpoch() !== epoch) {
      // nothing of it is shown any more: a later session's writes on the key are not tainted by it
      for (const { keyHash, entry } of shown) finishEntry(keyHash, entry, false);
      throw err;
    }
    for (const { queryKey, keyHash, before, after, entry } of shown) {
      finishEntry(keyHash, entry, true);
      const current = queryClient.getQueryData(queryKey);
      // Nothing was read here before: what shows is made up. setQueryData(undefined) does nothing, so reset it
      // only when nothing else populated or changed the key since.
      if (before === undefined) {
        if (current === after && !entry.tainted) void queryClient.resetQueries({ queryKey, exact: true });
        else if (w.revert) queryClient.setQueryData(queryKey, (c: unknown) => (w.revert as NonNullable<Write<T>['revert']>)(c, err));
        else void queryClient.invalidateQueries({ queryKey });
        continue;
      }
      if (w.revert) queryClient.setQueryData(queryKey, (c: unknown) => (w.revert as NonNullable<Write<T>['revert']>)(c, err));
      else if (!entry.tainted && current === after) queryClient.setQueryData(queryKey, before);
      else void queryClient.invalidateQueries({ queryKey });
      // Changed meanwhile by someone else (409): read the truth.
      if (conflict(err)) void queryClient.invalidateQueries({ queryKey });
    }
    if (w.wait && conflict(err)) for (const queryKey of keys) void queryClient.invalidateQueries({ queryKey });
    throw err;
  }
  for (const { keyHash, entry } of shown) finishEntry(keyHash, entry, false);
  if (sessionEpoch() !== epoch) return answer;
  for (const queryKey of keys) {
    // Only what was read: a change shown after the answer never makes up a list that was not on screen.
    if (w.wait && queryClient.getQueryData(queryKey) !== undefined) show(queryKey);
    if (w.settle) queryClient.setQueryData(queryKey, (current: unknown) => (w.settle as NonNullable<Write<T>['settle']>)(current, answer));
    // No topic brings this area's echo: read it again (README, areas with no live topic).
    if (isQuiet(queryKey)) void queryClient.invalidateQueries({ queryKey });
  }
  return answer;
}
