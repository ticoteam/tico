// Per-device preferences in localStorage, every key prefixed `tico-next:` so the old app's keys never collide.
// Storage can be missing or throw (private windows, blocked site data): reads fall back to memory and the default.
import { useCallback, useSyncExternalStore } from 'react';

const PREFIX = 'tico-next:';
const memory = new Map<string, string>();
/** Who reads each pref, by its stored key: a write tells that pref's readers alone, never every pref on the page. */
const listeners = new Map<string, Set<() => void>>();

function storage(): Storage | null {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

function readRaw(key: string): string | null {
  const k = PREFIX + key;
  if (memory.has(k)) return memory.get(k)!;
  try {
    const s = storage();
    if (s) return s.getItem(k);
  } catch {
    // storage unavailable
  }
  return null;
}

export function readPref<T>(key: string, fallback: T): T {
  const raw = readRaw(key);
  if (raw == null) return fallback;
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}

export function writePref<T>(key: string, value: T): void {
  const k = PREFIX + key;
  const raw = JSON.stringify(value);
  try {
    const s = storage();
    if (s) {
      s.setItem(k, raw);
      memory.delete(k);
    } else memory.set(k, raw);
  } catch {
    // full or blocked: memory keeps it for this tab
    memory.set(k, raw);
  }
  tell(k);
}

/** Forget a preference: it reads as its default again, here and in every other tab. */
export function removePref(key: string): void {
  const k = PREFIX + key;
  memory.delete(k);
  try {
    storage()?.removeItem(k);
  } catch {
    // blocked: memory is already clear
  }
  tell(k);
}

function tell(k: string): void {
  const held = listeners.get(k);
  if (held) for (const fn of [...held]) fn();
}

// Another tab changed a pref: one window listener for the page, telling that pref's readers; a cleared storage
// (`key` null) tells every reader.
function onStorage(e: StorageEvent): void {
  if (e.key == null) {
    for (const k of [...listeners.keys()]) tell(k);
  } else if (e.key.startsWith(PREFIX)) tell(e.key);
}

function subscribeTo(key: string, fn: () => void): () => void {
  const k = PREFIX + key;
  if (!listeners.size) window.addEventListener('storage', onStorage);
  const held = listeners.get(k) ?? new Set<() => void>();
  listeners.set(k, held);
  held.add(fn);
  return () => {
    held.delete(fn);
    if (!held.size && listeners.get(k) === held) listeners.delete(k);
    if (!listeners.size) window.removeEventListener('storage', onStorage);
  };
}

/** A preference as state. Keys carry a version (`theme.v1`) so a shape change starts fresh. */
export function usePref<T>(key: string, fallback: T): [T, (value: T) => void] {
  // the raw string is the snapshot so the value is stable between renders
  const subscribe = useCallback((fn: () => void) => subscribeTo(key, fn), [key]);
  const raw = useSyncExternalStore(subscribe, () => readRaw(key), () => null);
  let value = fallback;
  if (raw != null) {
    try {
      value = JSON.parse(raw) as T;
    } catch {
      // keep the fallback
    }
  }
  const set = useCallback((v: T) => writePref(key, v), [key]);
  return [value, set];
}
