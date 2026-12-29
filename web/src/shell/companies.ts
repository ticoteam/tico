import { useSyncExternalStore } from 'react';
import { desktop, type TicoDesktop } from '@/desktop';

/* The companies this person is in. Only the desktop app knows them: its bridge, `window.tico` (desktop.ts), lists
   them and switches the window to another one. In a browser there is no bridge, and a company is its own address:
   the menu shows this one only (platforms.md 4.10). */

export interface Company {
  id: string;
  name: string;
  /** The company the window shows. */
  active: boolean;
  /** The company of this page. */
  self: boolean;
  needs: number;
}
/** The desktop bridge's companies, or null in a browser. */
export const companiesBridge = (): TicoDesktop['companies'] | null => desktop()?.companies ?? null;

// One IPC subscription shared by every `useCompanies()` caller (title bar, menu, etc.), avoiding duplicate
// `companies:list` invokes and redundant listener churn on each broadcast.
let snapshot: Company[] | null = null;
let boundBridge: TicoDesktop['companies'] | null = null;
let unbindBridge: (() => void) | null = null;
let fetchGen = 0;
const listeners = new Set<() => void>();

function notify(): void {
  for (const fn of [...listeners]) fn();
}

function attachBridge(bridge: TicoDesktop['companies'] | null): void {
  if (boundBridge === bridge) return;
  unbindBridge?.();
  unbindBridge = null;
  boundBridge = bridge;
  snapshot = null;
  const gen = ++fetchGen;
  if (!bridge) return;
  unbindBridge = bridge.onChange((list) => {
    if (boundBridge !== bridge) return;
    snapshot = list;
    notify();
  });
  void bridge.list().then(
    (list) => {
      if (fetchGen !== gen || boundBridge !== bridge || snapshot !== null) return;
      snapshot = list;
      notify();
    },
    () => undefined,
  );
}

function subscribe(onStoreChange: () => void): () => void {
  listeners.add(onStoreChange);
  attachBridge(companiesBridge());
  return () => {
    listeners.delete(onStoreChange);
    if (listeners.size === 0) attachBridge(null);
  };
}

function getSnapshot(): Company[] | null {
  const b = companiesBridge();
  return b && b === boundBridge ? snapshot : null;
}

/** Every company, from the desktop; null in a browser (or until the list arrives). */
export function useCompanies(): Company[] | null {
  return useSyncExternalStore(subscribe, getSnapshot, () => null);
}
