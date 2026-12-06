import { useSyncExternalStore } from 'react';
import { usePref } from './prefs';

/** Which of the person's threads with Tico is open (OPEN_THREAD_KEY): null for Main, 'new' for one not started yet, else
    its id. Tico's dock writes it; Tasks' This thread reads it. */
export const OPEN_THREAD_KEY = 'tico.thread.v1';

/* The thread Tico shows, as Tico resolved it (a saved one archived or gone is Main), published by Tico's sheet so This
   thread lists the same one. Until Tico has drawn, the saved pick. */
let shown: string | null | undefined;
const subs = new Set<() => void>();
export function publishShownThread(t: string | null): void {
  if (shown === t) return;
  shown = t;
  for (const f of subs) f();
}
const subscribe = (f: () => void) => {
  subs.add(f);
  return () => void subs.delete(f);
};
export function useShownThread(): string | null {
  const [saved] = usePref<string | null>(OPEN_THREAD_KEY, null);
  const now = useSyncExternalStore(subscribe, () => shown);
  return now === undefined ? saved : now;
}
