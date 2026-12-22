/* The app's own files failing to load. Every page is its own chunk (the router splits them), and a release replaces
   them: a tab opened before it asks for files that are gone. Vite says so with `vite:preloadError`; a script or
   stylesheet of ours failing, or a dynamic import the router did not catch, says the same. Reloading fetches the new
   build. A stylesheet that fails is asked for a few more times first: a restart answers 502 for a moment. What still
   fails is said by the part of the page that needed it (PageFault, OverlayFailed), and the rest stays usable. Only this
   origin's files count: an extension's or the network's script failing says nothing about Tico. */

import type { AnyRouter, RouterHistory } from '@tanstack/react-router';
import { useSyncExternalStore } from 'react';
import { callState, isCallActive } from '@/features/calls/routing';
import { loadingReporter } from '@/features/support/routing';
import { toast } from '@/kit/Toast';
import { behind, onBuildChange, sameBuild, thisBuild } from '@/lib/build';
import { PRESS_LOST } from '@/lib/pressLost';
import { signedIn } from './queries';

const own = (url: string): boolean => {
  try {
    return new URL(url, location.href).origin === location.origin;
  } catch {
    return false;
  }
};

const isOwnSheet = (t: unknown): t is HTMLLinkElement => t instanceof HTMLLinkElement && t.rel === 'stylesheet' && own(t.href);

/** How long after each failure a stylesheet is asked for again; after the last, its import fails. */
const SHEET_AGAIN_MS = [500, 1_500, 4_000];

/** Asks again for a stylesheet that did not load, in its own place in the head, while the import waiting on it (Vite's
    __vitePreload, which listens to the link it added) hears nothing. It then hears how that ended, on its own link. A
    link that failed for good is taken out: left in, the next import would take the file as loaded and draw unstyled (so
    would Vite's own note of it: web/scripts/ask-again.ts). */
function sheetRetries(): { hold: (e: Event) => boolean; stop: () => void } {
  const standIns = new Map<EventTarget, { first: HTMLLinkElement; tries: number }>();
  const timers = new Set<ReturnType<typeof setTimeout>>();
  const hold = (e: Event): boolean => {
    const link = e.target;
    if (e.type !== 'error' || !isOwnSheet(link)) return false;
    const { first, tries } = standIns.get(link) ?? { first: link, tries: 0 };
    standIns.delete(link);
    const wait = SHEET_AGAIN_MS[tries];
    // after a release the file is gone: asking again cannot help
    if (wait === undefined || behind()) {
      link.remove();
      if (link === first) return false;
      first.dispatchEvent(new Event('error'));
      return true;
    }
    e.stopImmediatePropagation();
    const timer = setTimeout(() => {
      timers.delete(timer);
      const next = link.cloneNode() as HTMLLinkElement;
      standIns.set(next, { first, tries: tries + 1 });
      next.addEventListener('load', () => {
        standIns.delete(next);
        first.dispatchEvent(new Event('load'));
      });
      link.replaceWith(next);
    }, wait);
    timers.add(timer);
    return true;
  };
  return { hold, stop: () => timers.forEach(clearTimeout) };
}

const IMPORT_FAILED = /dynamically imported module|Importing a module script failed|Unable to preload CSS/i;

const SHEET_FAILED = /Unable to preload CSS/i;

export function isAssetFailure(e: Event): boolean {
  if (e.type === 'vite:preloadError') return true;
  if (e.type === 'unhandledrejection' || e.type === PRESS_LOST) {
    const why: unknown = (e as PromiseRejectionEvent).reason;
    return IMPORT_FAILED.test(why instanceof Error ? why.message : String(why ?? ''));
  }
  const t = e.target;
  if (t instanceof HTMLScriptElement) return !!t.src && own(t.src);
  // not a modulepreload: the import that needs the file asks for it itself, and says so if it fails
  return isOwnSheet(t);
}

/* The card's one fact, held outside React: the shell that draws it may be the part that failed. */
let failed = false;
const shown = new Set<() => void>();
function setFailed(next: boolean): void {
  failed = next;
  for (const fn of [...shown]) fn();
}
const watch = (fn: () => void) => (shown.add(fn), () => void shown.delete(fn));
export const useAssetsFailed = (): boolean => useSyncExternalStore(watch, () => failed, () => false);

// This page is being left (by us): what fails meanwhile is the page going. For 5 s only: a leave prompt can be cancelled.
let leavingUntil = 0;
const leave = (go: () => void) => void ((leavingUntil = Date.now() + 5_000), go());

/** Not a full load now: a call joining or on would drop; a call page opens in place (the desktop's "Move the call back
    to the app" joins once its page is open); a file picked and not sent would go. Words in the chat box are kept. */
const stay = (to = '') => isCallActive(callState()) || to.startsWith('/call/') || !!document.querySelector('[data-unsent]');

/** Something is on screen: the shell, or a card in its place. What failed then says so in its own part. */
const drawn = () => !!document.getElementById('root')?.firstElementChild;

/** Recovery for the whole page, started once by main.tsx outside every React tree, so a part of the shell that fails
    to load cannot take it down. At the first of our files that does not load: a session that ended reloads (the server
    sends the page to sign-in); otherwise the page reloads once on its own. When it cannot (it already did, a call or a
    picked file would be lost, no answer from the server), or a reload would only ask for the same stylesheet again, the
    part that needed the file says so; the card shows only while nothing is drawn. After a release, page changes load
    whole. The stop is for tests. */
export function startRecovery(router?: AnyRouter): () => void {
  let asking = false;
  let unheard = false;
  let on = true;
  const sheets = sheetRetries();
  const fail = (e: Event) => {
    if (sheets.hold(e)) return;
    // the error reporter's own chunk (features/support/errors.ts): failing, it only turns reporting off
    if (e.type === 'vite:preloadError' && loadingReporter()) return;
    // The router reloads once on its own for a missing page module (lazyRouteComponent), past the checks here: its note
    // that it already did is written for it, under its own key, before the import's rejection reaches it.
    const why: unknown = (e as Event & { payload?: unknown }).payload;
    if (why instanceof Error)
      try {
        sessionStorage.setItem(`tanstack_router_reload:${why.message}`, '1');
      } catch {
        // no storage: the router cannot keep its note either
      }
    if (failed || Date.now() < leavingUntil || !isAssetFailure(e)) return;
    // an import nothing on the page waits on (a press): no part of the page will say it failed
    if (e.type === 'unhandledrejection' || e.type === PRESS_LOST) unheard = true;
    if (asking) return;
    asking = true;
    const sheet = why instanceof Error && SHEET_FAILED.test(why.message);
    // decided now (by the answer, the composer holding a picked file may be gone with its page) and again then (a call
    // or a file may have started meanwhile)
    const keep = stay();
    void signedIn().then((answer) => {
      asking = false;
      const say = unheard;
      unheard = false;
      // gone, or a full load the person started meanwhile
      if (!on || Date.now() < leavingUntil) return;
      if (answer === false) leave(() => location.reload());
      else if (answer === null || keep || stay() || (sheet && sameBuild()) || !reloadOnce()) {
        if (!drawn()) setFailed(true);
        else if (say) toast({ text: 'Could not load this view. Reload or try again.', kind: 'failed', action: { label: 'Reload', run: () => location.reload() } });
      }
    });
  };
  // A file's load error does not bubble: caught on the way down (capture).
  const kinds = [['vite:preloadError', false], ['unhandledrejection', false], [PRESS_LOST, false], ['error', true]] as const;
  for (const [kind, capture] of kinds) addEventListener(kind, fail, capture);
  const unfollow = router ? followBuild(router) : undefined;
  return () => {
    on = false;
    for (const [kind, capture] of kinds) removeEventListener(kind, fail, capture);
    unfollow?.();
    sheets.stop();
    leavingUntil = 0;
    setFailed(false);
  };
}

const RELOADED = 'tico-next:assets-reloaded';
const AGAIN_MS = 5 * 60_000;

/** Reloads the page, once per build in a few minutes: false, and no reload, when this build already did (its files
    still fail) or the tab cannot keep that note. */
function reloadOnce(): boolean {
  const build = thisBuild() ?? '';
  try {
    const last = JSON.parse(sessionStorage.getItem(RELOADED) ?? 'null') as { build?: unknown; at?: unknown } | null;
    if (last?.build === build && typeof last.at === 'number' && Date.now() - last.at < AGAIN_MS) return false;
    sessionStorage.setItem(RELOADED, JSON.stringify({ build, at: Date.now() }));
  } catch {
    return false;
  }
  leave(() => location.reload());
  return true;
}

const IDLE_RELOAD_MS = 60_000;
const IDLE_WINDOW_MS = 15_000;

function isEditing(): boolean {
  const el = document.activeElement;
  if (!(el instanceof HTMLElement)) return false;
  if (/^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)) return true;
  if (el.isContentEditable) return true;
  // jsdom does not implement HTMLElement.prototype.isContentEditable
  const ce = el.closest('[contenteditable]');
  return !!ce && ce.getAttribute('contenteditable') !== 'false';
}

function idleBlocked(): boolean {
  return (
    stay() ||
    !!document.querySelector('[role="dialog"],[role="alertdialog"],dialog[open]') ||
    isEditing()
  );
}

/** While the server serves another build than this page's: the next page change is a full load of its address (the
    page changes anyway, so nothing is lost), and nothing is preloaded (those files are gone), unless `stay`. When a
    tab returns to view after being hidden for at least IDLE_RELOAD_MS, it also converges to the new build if nothing
    active would be interrupted. */
function followBuild(router: AnyRouter): () => void {
  const preload = router.preloadRoute;
  router.preloadRoute = ((opts) => (behind() ? Promise.resolve(undefined) : preload.call(router, opts as never))) as typeof preload;
  const unblock = (router.history as RouterHistory).block({
    enableBeforeUnload: false,
    blockerFn: ({ currentLocation, nextLocation, action }) => {
      const to = nextLocation.href;
      if (!behind() || nextLocation.pathname === currentLocation.pathname || !own(to) || stay(to)) return false;
      if (action === 'PUSH') leave(() => location.assign(to));
      else if (action === 'REPLACE') leave(() => location.replace(to));
      // Back or Forward: the address is the next page's already
      else leave(() => location.reload());
      return action === 'PUSH' || action === 'REPLACE';
    },
  });

  let hiddenAt: number | null = null;
  let windowUntil = 0;
  let windowTimer: ReturnType<typeof setTimeout> | undefined;
  const clearWindow = () => {
    windowUntil = 0;
    if (windowTimer !== undefined) {
      clearTimeout(windowTimer);
      windowTimer = undefined;
    }
  };
  const tryIdleReload = () => {
    if (!behind() || idleBlocked()) return;
    if (reloadOnce()) clearWindow();
  };
  const onVisibility = () => {
    if (document.visibilityState === 'hidden') {
      if (hiddenAt === null) hiddenAt = Date.now();
      clearWindow();
      return;
    }
    if (document.visibilityState === 'visible' && hiddenAt !== null) {
      const away = Date.now() - hiddenAt;
      hiddenAt = null;
      if (away >= IDLE_RELOAD_MS) {
        clearWindow();
        windowUntil = Date.now() + IDLE_WINDOW_MS;
        windowTimer = setTimeout(clearWindow, IDLE_WINDOW_MS);
        tryIdleReload();
      }
    }
  };
  document.addEventListener('visibilitychange', onVisibility);
  const unwatchBuild = onBuildChange(() => {
    if (Date.now() < windowUntil && document.visibilityState === 'visible') {
      tryIdleReload();
    }
  });

  return () => {
    router.preloadRoute = preload;
    unblock();
    document.removeEventListener('visibilitychange', onVisibility);
    unwatchBuild();
    clearWindow();
  };
}
