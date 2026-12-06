export { usePref, readPref, writePref, removePref } from './prefs';
export { useTheme, setThemeChoice, applyTheme, THEME_KEY, type Theme } from './theme';
/** Which of the person's threads with Tico is open: null for Main, 'new' for one not started yet, else its id (Tico's
    dock writes it; Tasks' This thread reads it). */
export const OPEN_THREAD_KEY = 'tico.thread.v1';
