// What this device keeps of the threads: which one is open, the dock's order and length, and the icons picked by hand
// (prefs, so every tab follows), and whether the phone's sheet of threads is up (this tab only).
import { useSyncExternalStore } from 'react';
import { OPEN_THREAD_KEY, readPref, usePref, writePref } from '@/prefs';
import type { IconPicks, Open } from './model';

const OPEN = OPEN_THREAD_KEY;
export const useOpenThread = () => usePref<Open>(OPEN, null);
/** The open thread now, and opening one, outside React: a send or an archive that answers after the person moved on
    reads it then. */
export const openNow = (): Open => readPref<Open>(OPEN, null);
export const setOpenNow = (o: Open): void => writePref(OPEN, o);
export const useDockOrder = () => usePref<string[]>('tico.dock.v1', []);
/** How many threads the dock drew last: their place is held while they are read. */
export const useDockRows = () => usePref<number>('tico.dock.rows.v1', 0);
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

let draftTitle = '';
const titleTold = new Set<() => void>();
const tellTitle = () => titleTold.forEach((fn) => fn());

/** The name typed on New thread before its first message is sent (this tab only; cleared once the thread starts). */
export const newThreadTitleNow = (): string => draftTitle;

export function setNewThreadTitle(next: string): void {
  if (draftTitle === next) return;
  draftTitle = next;
  tellTitle();
}

export function useNewThreadTitle(): string {
  return useSyncExternalStore(
    (fn) => {
      titleTold.add(fn);
      return () => titleTold.delete(fn);
    },
    () => draftTitle,
    () => '',
  );
}
