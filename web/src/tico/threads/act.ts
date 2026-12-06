// Archive and bring back, as the dock, the head's menu and ⌘⇧S do it: the thread stays where it is, busy, until the
// server answers; then it leaves with a toast whose Undo brings it back.
import { useSyncExternalStore } from 'react';
import { toast } from '@/kit/Toast';
import type { AsstThread, Open } from './model';
import { archiveThread } from './queries';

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

/** Archives `t` (never Main); the open thread gives way to Main once the server has taken it. */
export async function archive(t: AsstThread, open: Open, setOpen: (o: Open) => void): Promise<void> {
  if (t.main || busy.has(t.id)) return;
  mark(t.id, true);
  try {
    await archiveThread(t, true);
    if (open === t.id) setOpen(null);
    toast({ text: 'Archived', name: short(t.title), action: { label: 'Undo', run: () => void restore(t, setOpen) } });
  } catch {
    toast({ text: "Couldn't archive", name: short(t.title), kind: 'failed' });
  } finally {
    mark(t.id, false);
  }
}

/** Brings an archived thread back and opens it. */
export async function restore(t: AsstThread, setOpen: (o: Open) => void): Promise<void> {
  if (busy.has(t.id)) return;
  mark(t.id, true);
  try {
    await archiveThread(t, false);
    setOpen(t.id);
  } catch {
    toast({ text: "Couldn't bring back", name: short(t.title), kind: 'failed' });
  } finally {
    mark(t.id, false);
  }
}
