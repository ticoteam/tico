// What this device keeps of the threads: which one is open, the dock's order and the icons picked by hand (prefs, so
// every tab follows), and whether the phone's sheet of threads is up (this tab only).
import { useSyncExternalStore } from 'react';
import { usePref } from '@/prefs';
import type { IconPicks, Open } from './model';

export const useOpenThread = () => usePref<Open>('tico.thread.v1', null);
export const useDockOrder = () => usePref<string[]>('tico.dock.v1', []);
export const useIconPicks = () => usePref<IconPicks>('tico.icons.v1', {});

let sheetUp = false;
const told = new Set<() => void>();
const tell = () => told.forEach((fn) => fn());

/** The phone's sheet of threads: up or down (Tico's mark on the bar, pressed with Tico's card already up, raises it). */
export function setThreadSheet(up: boolean): void {
  if (sheetUp === up) return;
  sheetUp = up;
  tell();
}

export function useThreadSheet(): boolean {
  return useSyncExternalStore(
    (fn) => {
      told.add(fn);
      return () => told.delete(fn);
    },
    () => sheetUp,
    () => false,
  );
}
