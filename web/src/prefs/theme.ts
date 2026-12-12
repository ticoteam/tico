/* The theme, a device pref (`theme.v1`): Tico light, dark, system or an illustrated palette. public/boot.js sets
   `<html data-theme>` before the first paint; this keeps it right afterwards (Settings, other tabs, the system). */
import { useEffect } from 'react';
import { usePref, writePref } from './prefs';

export const choices = ['system', 'light', 'dark', 'sky', 'cats', 'garden', 'freight', 'wave', 'graphite'] as const;
export type Theme = (typeof choices)[number];
export const themeNames: Record<Theme, string> = {
  system: 'System',
  light: 'Tico Light',
  dark: 'Tico Dark',
  sky: 'Cloud Harbor',
  cats: 'Laser Cats',
  garden: 'In Bloom',
  freight: 'Deep Freight',
  wave: 'Synth 86',
  graphite: 'Graphite',
};
export const THEME_KEY = 'theme.v1';

const LIGHT = '(prefers-color-scheme: light)';
const systemLight = () => typeof window.matchMedia === 'function' && window.matchMedia(LIGHT).matches;

/** The window's ground in each theme (styles/tokens.css --ground), for when the styles have not loaded. */
const GROUND = { light: '#E9E9E9', dark: '#0B0B0B' } as const;

/** Dark unless chosen light, or "system" on a light device: what boot.js does. The theme-color follows, so a browser's
    bar and the iPhone app's own chrome (WKWebView themeColor) take the page's ground with no message of their own. */
export function applyTheme(theme: unknown): void {
  const light = theme === 'sky' || theme === 'garden' || theme === 'light' || (theme === 'system' && systemLight());
  const root = document.documentElement;
  if (choices.slice(3).some((choice) => choice === theme)) {
    root.dataset.skin = String(theme);
    const existing = document.querySelector<HTMLLinkElement>('#tico-palettes');
    const sheet = existing ?? document.createElement('link');
    // Boot may have started this request. Refresh the browser bar once the selected palette is available.
    sheet.onload = () => applyTheme(root.dataset.skin ?? root.dataset.theme);
    sheet.onerror = () => sheet.remove();
    if (!existing) {
      sheet.id = 'tico-palettes';
      sheet.rel = 'stylesheet';
      sheet.href = import.meta.env.BASE_URL + 'looks/palettes.css';
      document.head.appendChild(sheet);
    }
  } else delete root.dataset.skin;
  root.setAttribute('data-theme', light ? 'light' : 'dark');
  let meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  if (!meta) {
    meta = document.createElement('meta');
    meta.name = 'theme-color';
    document.head.append(meta);
  }
  const ground = getComputedStyle(root).getPropertyValue('--ground').trim();
  meta.content = ground || GROUND[light ? 'light' : 'dark'];
}

/** Saves the choice on this device and applies it at once. */
export function setThemeChoice(theme: Theme): void {
  writePref(THEME_KEY, theme);
  applyTheme(theme);
}

/** Mounted once at the app's root. Follows the pref, and the device while the pref is "system". */
export function useTheme(): void {
  const [theme] = usePref<Theme>(THEME_KEY, 'dark');
  useEffect(() => {
    applyTheme(theme);
    if (theme !== 'system' || typeof window.matchMedia !== 'function') return;
    const q = window.matchMedia(LIGHT);
    const follow = () => applyTheme('system');
    q.addEventListener('change', follow);
    return () => q.removeEventListener('change', follow);
  }, [theme]);
}
