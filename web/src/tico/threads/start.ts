// Starting a thread from the New thread box: one start at a time for each draft, whatever mounts and unmounts the box
// meanwhile. A failed start keeps its idempotency key, so trying again can never make a second thread.
import { useSyncExternalStore } from 'react';
import { newId } from '@/lib/ids';
import { NEW, titleFrom } from './model';
import { createThread } from './queries';
import { openNow, setOpenNow } from './state';

interface Start {
  key: string;
  run: Promise<boolean> | null;
}
const starts = new Map<string, Start>();
const told = new Set<() => void>();
const tell = () => told.forEach((fn) => fn());

/** Whether the draft's start is on its way (its box stays busy, wherever it is drawn again). */
export function useStarting(draft: string): boolean {
  return useSyncExternalStore(
    (fn) => {
      told.add(fn);
      return () => told.delete(fn);
    },
    () => !!starts.get(draft)?.run,
    () => false,
  );
}

/**
 * Starts a thread for the first message `text` of the draft `draft`, then `send`s the message into it. The thread
 * opens only if New thread is still what shows when it exists. Resolves false when the start failed (the draft stays);
 * a start already on its way for this draft is the one it waits on, and sends nothing again.
 */
export function startThread(draft: string, text: string, send: (id: string) => void): Promise<boolean> {
  let s = starts.get(draft);
  if (s?.run) return s.run;
  if (!s) starts.set(draft, (s = { key: newId(), run: null }));
  const start = s;
  start.run = createThread(start.key, titleFrom(text)).then(
    (t) => {
      starts.delete(draft);
      if (openNow() === NEW) setOpenNow(t.id);
      send(t.id);
      return true;
    },
    () => {
      start.run = null;
      return false;
    },
  );
  void start.run.finally(tell);
  tell();
  return start.run;
}
