// Who asks on the Inbox card on screen (a teammate's actor id), for the desk's Team column to light while the Inbox is
// the mode. Device state of this tab only: the card shown says it, and leaving the Inbox clears it.
import { useSyncExternalStore } from 'react';

let asker: string | null = null;
const told = new Set<() => void>();

export function setInboxAsker(id: string | null): void {
  if (asker === id) return;
  asker = id;
  told.forEach((fn) => fn());
}

export function useInboxAsker(): string | null {
  return useSyncExternalStore(
    (fn) => {
      told.add(fn);
      return () => told.delete(fn);
    },
    () => asker,
    () => null,
  );
}
