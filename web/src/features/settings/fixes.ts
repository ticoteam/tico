import { newAddressFor } from '@/oldAddress/map';
import type { HealthFix } from './queries';

/* A health check's fix names an old-app address (backend/health.py `_fix`). Here it becomes the new app's address,
   from the menu's pages (actions/copy.ts `pages`, which features may not import) and Settings' own sections. A fix
   whose page has no new address yet keeps its words and loses its link. */

const SETTINGS_TAB: Record<string, string> = {
  devices: '/settings/computers',
  bots: '/settings/agents',
  models: '/settings/providers',
  providers: '/settings/providers',
  subscriptions: '/settings/providers',
  runs: '/settings/history',
  billing: '/settings/billing',
  cloud: '/library/tools',
};

const OLD: ReadonlyArray<readonly [RegExp, (m: RegExpExecArray) => string | null]> = [
  [/^#\/tasks\/?$/, () => '/tasks'],
  [/^#\/tasks\/([^/?#]+)$/, (m) => `/task/${m[1]}`],
  [/^#\/usage$/, () => '/company/usage'],
  [/^#\/listening$/, () => '/company/listening'],
  [/^#\/changelog$/, () => '/settings/changelog'],
  // Settings › General's Repositories card, landed on (SettingsPage `open`): Health's "Choose a repository".
  [/^#\/settings\/general\/set-repos$/, () => '/settings/general?open=setting:repositories'],
  [/^#\/tools\/webhooks(\/.*)?$/, (m) => newAddressFor(m[0])],
  [/^#\/tools(\/.*)?$/, () => '/library/tools'],
  [/^#\/settings\/(?:models|providers|subscriptions)(\/.*)?$/, () => '/settings/providers'],
  [/^#\/bot\/([^/?#]+)\/computer$/, (m) => `/team/${m[1]}?tab=computer`],
  [/^#\/bot\/([^/?#]+)\/settings$/, (m) => `/team/${m[1]}?tab=settings`],
  [/^#\/bot\/([^/?#]+)(\/.*)?$/, (m) => `/team/${m[1]}`],
  [/^#\/computers\/([^/?#]+)(\/.*)?$/, (m) => `/settings/computers?open=${m[1]}`],
];

/** Where a fix goes in this app, an outside page, or null for words only. */
export function fixHref(f: Partial<HealthFix>): string | null {
  if (f.click === '#new-version') return '/settings/general?open=setting:version';
  const href = f.href ?? '';
  if (/^https:\/\//.test(href)) return href;
  if (href === '#/settings') return (f.tab && SETTINGS_TAB[f.tab]) || null;
  for (const [re, to] of OLD) {
    const m = re.exec(href);
    if (m) return to(m);
  }
  return href.startsWith('#/') ? newAddressFor(href) : null;
}
