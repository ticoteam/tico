// Archive and bring back, as the dock, the head's menu and ⌘⇧S do it: the thread stays where it is, busy, until the
// server answers; then it leaves with a toast whose Undo brings it back.
import { refusalFor } from '@/actions';
import { useSyncExternalStore } from 'react';
import { toast } from '@/kit/Toast';
import type { AsstThread } from './model';
import { archiveThread } from './queries';
import { openNow, setOpenNow } from './state';

const busy = new Set<string>();
const told = new Set<() => void>();
const mark = (id: string, on: boolean) => {
  if (on) busy.add(id);
  else busy.delete(id);
  told.forEach((fn) => fn());
};

/** Whether the thread is being archived or brought back right now. */
export function useBusy(id: string): boolean {
  return useSyncExternalStore(
    (fn) => {
      told.add(fn);
      return () => told.delete(fn);
    },
    () => busy.has(id),
    () => false,
  );
}

const short = (title: string) => (title.length > 32 ? `${title.slice(0, 31)}…` : title);

/** Archives `t` (never Main). Once the server has taken it, Main shows in its place if it is still what shows: a
    thread the person moved to meanwhile stays. */
export async function archive(t: AsstThread): Promise<void> {
  if (t.main || busy.has(t.id)) return;
  mark(t.id, true);
  try {
    await archiveThread(t, true);
    if (openNow() === t.id) setOpenNow(null);
    toast({ text: 'Archived', name: short(t.title), action: { label: 'Undo', run: () => void restore(t) } });
  } catch (e) {
    toast({ name: short(t.title), ...refusalFor(e, "Couldn't archive") });
  } finally {
    mark(t.id, false);
  }
}

/** Brings an archived thread back and opens it; resolves whether the server took it. */
export async function restore(t: AsstThread, open: (id: string) => void = setOpenNow): Promise<boolean> {
  if (busy.has(t.id)) return false;
  mark(t.id, true);
  try {
    await archiveThread(t, false);
    open(t.id);
    return true;
  } catch (e) {
    toast({ name: short(t.title), ...refusalFor(e, "Couldn't bring back") });
    return false;
  } finally {
    mark(t.id, false);
  }
}
