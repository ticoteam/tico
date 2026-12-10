import { useSyncExternalStore } from 'react';

/* Whether Tico support's popover is open. The shell's own state, not the address: the popover floats over any page, a
   teammate's view or a second chat (`?chat=`) and changes none of them. An old link's `?chat=support` (and `#/help`)
   opens it, and the root then takes that word off the address. */
let open = false;
const watchers = new Set<() => void>();

export function setSupportOpen(next: boolean): void {
  if (next === open) return;
  open = next;
  for (const w of watchers) w();
}

export const supportOpen = (): boolean => open;

const watch = (w: () => void) => {
  watchers.add(w);
  return () => void watchers.delete(w);
};

export function useSupportOpen(): boolean {
  return useSyncExternalStore(watch, supportOpen, supportOpen);
}
