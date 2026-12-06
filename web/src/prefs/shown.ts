import { useSyncExternalStore } from 'react';
import { usePref } from './prefs';

/** Which of the person's threads with Tico is open (OPEN_THREAD_KEY): null for Main, 'new' for one not started yet, else
    its id. Tico's dock writes it; Tasks' This thread reads it. */
export const OPEN_THREAD_KEY = 'tico.thread.v1';

/* The thread Tico shows, as Tico resolved it (a saved one archived or gone is Main), published by Tico's sheet so This
   thread lists the same one: for the pick saved when it resolved it, cleared when the sheet goes. Else the saved pick. */
let shown: { forOpen: string | null; shown: string | null } | null = null;
const subs = new Set<() => void>();
const tell = () => {
  for (const f of subs) f();
};
export function publishShownThread(forOpen: string | null, t: string | null): void {
  if (shown?.forOpen === forOpen && shown.shown === t) return;
  shown = { forOpen, shown: t };
  tell();
}
export function clearShownThread(): void {
  if (!shown) return;
  shown = null;
  tell();
}
const subscribe = (f: () => void) => {
  subs.add(f);
  return () => void subs.delete(f);
};
export function useShownThread(): string | null {
  const [saved] = usePref<string | null>(OPEN_THREAD_KEY, null);
  const now = useSyncExternalStore(subscribe, () => shown);
  return now && now.forOpen === saved ? now.shown : saved;
}
