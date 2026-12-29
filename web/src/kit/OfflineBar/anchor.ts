import { useSyncExternalStore } from 'react';

/* Where the app's one offline bar stands. Nothing per chat or per page draws its own: the shell draws the bar once, in
   the slot named here, and in the menu's foot when no slot is named. A message box being typed in names the slot right
   above it (`typing`); the phone names the slot right above its bar of icons (`bar`). Typing wins. */

export type OfflinePlace = 'typing' | 'bar';

const slots: Record<OfflinePlace, HTMLElement | null> = { typing: null, bar: null };
let current: HTMLElement | null = null;
const listeners = new Set<() => void>();

/**
 * Name `el` as the slot for `place`, or clear it (`el` null). A clear names the element it clears (`was`): a box that
 * lost the focus after another box took it leaves the newer one's slot alone.
 */
export function setOfflineSlot(place: OfflinePlace, el: HTMLElement | null, was?: HTMLElement | null): void {
  if (el === null && was !== undefined && slots[place] !== was) return;
  if (slots[place] === el) return;
  slots[place] = el;
  const next = slots.typing ?? slots.bar;
  if (next === current) return;
  current = next;
  for (const fn of [...listeners]) fn();
}

const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => void listeners.delete(fn);
};

/** The element the offline bar is drawn in now, or null: the menu's foot. */
export function useOfflineSlot(): HTMLElement | null {
  return useSyncExternalStore(
    subscribe,
    () => current,
    () => null,
  );
}
