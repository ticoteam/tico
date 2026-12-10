import { useRouter, type RouterHistory } from '@tanstack/react-router';
import { useCallback, useSyncExternalStore } from 'react';
import { isMac } from '@/actions';
import { hasOpenModal, isComposing } from '@/lib';

/* Back and Forward inside the app: the title bar's arrows, ⌘[ and ⌘] (Alt+← and Alt+→ off a Mac). The desktop app
   has no browser buttons, so these are the only way back there. A step's place is TanStack's `__TSR_index`, which a
   reload keeps: 0 is the first page this tab opened in the app, and the step before it is another site or nothing, so
   Back stops there. What lies ahead is only what this session stepped back over: the furthest step seen since the
   last push, which drops everything after it (a reload forgets it, so Forward waits for the next step back). */

type Watched = Pick<RouterHistory, 'location' | 'subscribe' | 'back' | 'forward'>;

export interface HistoryNav {
  canBack: boolean;
  canForward: boolean;
}

let watched: Watched | null = null;
let unwatch = () => {};
let at = 0;
let far = 0;
let now: HistoryNav = { canBack: false, canForward: false };
const listeners = new Set<() => void>();

const indexOf = (state: unknown): number => {
  const i = (state as { __TSR_index?: unknown } | null)?.__TSR_index;
  return typeof i === 'number' ? i : 0;
};

function settle() {
  const canBack = at > 0;
  const canForward = at < far;
  if (canBack === now.canBack && canForward === now.canForward) return;
  now = { canBack, canForward };
  for (const l of listeners) l();
}

/** Start following a history's steps (once per history; a new one starts over). */
export function watchHistory(history: Watched): void {
  if (watched === history) return;
  unwatch();
  watched = history;
  at = far = indexOf(history.location.state);
  unwatch = history.subscribe(({ location, action }) => {
    at = indexOf(location.state);
    far = action.type === 'PUSH' ? at : Math.max(far, at);
    settle();
  });
  settle();
}

/** Whether Back and Forward have somewhere to go in the app right now. */
export const historyNav = (): HistoryNav => now;

/** Back or Forward, when the step is in the app; false when there is none. */
export function step(history: Watched, to: 'back' | 'forward'): boolean {
  watchHistory(history);
  if (to === 'back' ? !now.canBack : !now.canForward) return false;
  if (to === 'back') history.back();
  else history.forward();
  return true;
}

/** The step a key press asks for: ⌘[ and ⌘] on a Mac, Alt+← and Alt+→ elsewhere, with no other modifier. */
export function stepOfKey(e: Pick<KeyboardEvent, 'key' | 'metaKey' | 'ctrlKey' | 'altKey' | 'shiftKey'>, mac: boolean): 'back' | 'forward' | null {
  if (e.shiftKey || e.ctrlKey) return null;
  if (mac) {
    if (!e.metaKey || e.altKey) return null;
    return e.key === '[' ? 'back' : e.key === ']' ? 'forward' : null;
  }
  if (!e.altKey || e.metaKey) return null;
  return e.key === 'ArrowLeft' ? 'back' : e.key === 'ArrowRight' ? 'forward' : null;
}

/* in a field the same keys outdent, move by word or belong to the editor; a dialog keeps its own place */
const typing = (t: EventTarget | null) =>
  t instanceof HTMLElement &&
  (/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName) || t.isContentEditable || !!t.closest('[contenteditable]:not([contenteditable="false"])'));

/** The Back and Forward keys, on the whole window. Returns how to remove them. */
export function installHistoryKeys(history: Watched, mac = isMac()): () => void {
  watchHistory(history);
  const on = (e: KeyboardEvent) => {
    if (e.defaultPrevented || e.repeat || isComposing(e)) return;
    const to = stepOfKey(e, mac);
    if (!to || typing(e.target) || hasOpenModal(e.target)) return;
    if (step(history, to)) e.preventDefault();
  };
  window.addEventListener('keydown', on);
  return () => window.removeEventListener('keydown', on);
}

/** Back and Forward for the title bar's arrows, following the router's history. */
export function useHistoryNav(): HistoryNav & { back: () => void; forward: () => void } {
  const { history } = useRouter();
  const subscribe = useCallback(
    (fn: () => void) => {
      watchHistory(history);
      listeners.add(fn);
      return () => {
        listeners.delete(fn);
      };
    },
    [history],
  );
  const nav = useSyncExternalStore(subscribe, historyNav, historyNav);
  return {
    ...nav,
    back: () => void step(history, 'back'),
    forward: () => void step(history, 'forward'),
  };
}
