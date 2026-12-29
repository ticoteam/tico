import { createRouter } from '@tanstack/react-router';
import { queryClient } from '@/data/query-client';
import { takeHelperCode } from '@/features/library/routing';
import { validateFleetSearch } from '@/features/fleet/routing';
import { validateListeningSearch } from '@/features/routines/routing';
import { newAddressFor, opensTask } from '@/oldAddress/map';
import { hearListClicks, openTasksOver } from '@/lib';
import { PagePending } from '@/pagekinds';
import { routeTree } from '@/routeTree.gen';
import { PageFault } from '@/shell/PageFault';

/** Where the app lived before it moved to /: a link from then (a bookmark, an agent's message, an older desktop app)
    opens the same page. The server sends these on itself (backend/web_routes.py); this covers a page served as is. */
const OLD_BASE = /^\/next(?=[/?#]|$)[/\\]*/;

function movedAddress(href: string): string | null {
  return OLD_BASE.test(href) ? href.replace(OLD_BASE, '/') : null;
}

/** The address to open at startup in place of this one, or null to keep it. An old app address (`/#/task/12`, from mail,
    a push or a bookmark) opens its page here; one with no page opens home. A skills helper's code is taken out (and held
    for the Skills page), so it never sits in the address or history. */
export function startAddress(path: string, search: string, hash: string): string | null {
  if (hash.startsWith('#/')) return takeHelperCode(newAddressFor(hash) ?? '/');
  const moved = movedAddress(path);
  const at = (moved ?? path) + search;
  const clean = takeHelperCode(at);
  return moved !== null || clean !== at ? clean + hash : null;
}

/** An in-app link as the router takes it: an old app address (`/#/task/12`, `#/settings`, in a message or a server's
    answer) or a page from under /next opens at its new address. */
export function appHref(href: string): string {
  const at = movedAddress(href) ?? href;
  return /^\/?#\//.test(at) ? (newAddressFor(at) ?? '/') : at;
}

// Before the router is made (its history reads the address then), so the first render already has the new one.
const start = startAddress(location.pathname, location.search, location.hash);
if (start !== null) history.replaceState(history.state, '', start);

/** A page's place in the scroll cache: its path, on Listening each open watch (`?watch=`), and on Home each view or
    drilled-down branch (`by`, `view`, `focus`, `scope`) so returning from a teammate modal keeps its scroll place. */
export function scrollKey(l: { pathname: string; search: unknown }): string {
  if (l.pathname === '/company/listening') {
    const { watch } = validateListeningSearch((l.search ?? {}) as Record<string, unknown>);
    return watch ? `${l.pathname}?watch=${watch}` : l.pathname;
  }
  if (l.pathname === '/fleet') {
    const { by, view, focus, scope } = validateFleetSearch((l.search ?? {}) as Record<string, unknown>);
    const parts = [by && `by=${by}`, view && `view=${view}`, focus && `focus=${focus}`, scope && `scope=${scope}`].filter(Boolean);
    return parts.length ? `${l.pathname}?${parts.join('&')}` : l.pathname;
  }
  return l.pathname;
}

export const router = createRouter({
  routeTree,
  context: { queryClient },
  defaultPreload: 'intent',
  // the cache already holds what a hover preloaded; the router need not keep its own copy
  defaultPreloadStaleTime: 0,
  scrollRestoration: true,
  /* Places are kept per page, not per history step: opening a panel, a chat or a filter (the search) never moves the
     page, a page opens where it was left (Back included), and a page body never takes over the last page's place. */
  getScrollRestorationKey: scrollKey,
  scrollToTopSelectors: [
    '[data-scroll-restoration-id="page-body"]',
    '[data-scroll-restoration-id="mission-graph"]',
    '[data-scroll-restoration-id="mission-table"]',
  ],
  // a page that breaks while drawing shows its fault in its own place; the menu and Tico stay
  defaultErrorComponent: PageFault,
  // a page not in the cache: the old one stays 150 ms, then the page kind's bars, held at least 250 ms so they never flash
  defaultPendingComponent: PagePending,
  defaultPendingMs: 150,
  defaultPendingMinMs: 250,
});

/* A task opens over the page you are on (lib/openOver). */
openTasksOver(router, opensTask);
if (typeof document !== 'undefined') hearListClicks();

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router;
  }
}

// An old address followed inside the app (a plain `#/…` link in a message) opens its page, as one does at startup.
addEventListener('hashchange', () => {
  const to = location.hash.startsWith('#/') ? startAddress(location.pathname, location.search, location.hash) : null;
  if (to !== null) void router.navigate({ href: to, replace: true });
});
