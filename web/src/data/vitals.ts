// People's own speed, for the Health page (backend/flight.py web_timings, `flight_web`): the first page's largest
// paint (LCP) and each screen visit's slowest interaction (INP), each under its screen's template alone. Never the
// address, an id, the element, or who: the server keeps a histogram bucket per metric and screen.
import type { AnyRouter } from '@tanstack/react-router';
import { api } from '@/api/client';

export interface Reading {
  metric: 'lcp' | 'inp';
  route: string;
  ms: number;
}

// The app's screens the server knows (backend/flight.py WEB_SCREENS), by a route's first part; '/' is home.
const SCREENS = new Set(['calendar', 'call', 'company', 'flow', 'home', 'learned', 'library', 'needs-you', 'roadmap', 'settings', 'tags', 'task', 'tasks', 'team', 'threads', 'updates']);
// What stands for a page's own part there (backend/flight.py _PLACEHOLDERS); ':sub' for any other.
const PLACEHOLDERS: Record<string, string> = { task: ':task', thread: ':thread' };
const BATCH = 20; // backend/flight.py WEB_BATCH
const MAX_MS = 60_000; // backend/flight.py WEB_MAX_MS
// A screen change sends what waits only this long after the last send: a page that never hides (the desktop app)
// still sends, and clicking through screens does not send each time.
const SEND_EVERY_MS = 60_000;

/** A route template (`/team/$who`, `/tasks/$pipeline/$task/$tab`) as the server's screen: `/team/:sub`, `/tasks/:sub`.
    Null for a screen it does not know: nothing is sent for it. */
export function screenOf(template: string): string | null {
  const parts = template.split('/').filter(Boolean);
  const first = parts[0] ?? 'home';
  if (!SCREENS.has(first)) return null;
  return parts.length > 1 ? `/${first}/${PLACEHOLDERS[first] ?? ':sub'}` : `/${first}`;
}

interface Visit {
  route: string | null;
  /** When it began, on the page's clock (performance.now, as an event's startTime). */
  since: number;
  slowest: number;
}

/** Readings waiting to go, sent at most BATCH to a request. */
export function createVitals(send: (batch: Reading[]) => void, now: () => number = () => performance.now()) {
  const queue: Reading[] = [];
  let shown: string | undefined;
  let visit: Visit | null = null;
  // The visit a screen change just ended: the press that changed the screen is reported after the next paint, by
  // then on the new screen, so an interaction that began before the change still counts for it.
  let ended: Visit | null = null;
  let lastSent = now();
  // the first page's largest paint so far, kept until the person first acts or the page hides
  let lcp: number | null = null;
  let lcpDone = false;

  const add = (metric: Reading['metric'], route: string | null, ms: number) => {
    if (route && Number.isFinite(ms) && ms >= 0) queue.push({ metric, route, ms: Math.round(Math.min(ms, MAX_MS)) });
    if (queue.length >= BATCH) flush();
  };
  const close = (v: Visit | null) => {
    if (v && v.slowest > 0) add('inp', v.route, v.slowest);
    if (v) v.slowest = 0;
  };
  const settleLcp = () => {
    if (lcpDone || !visit) return;
    lcpDone = true;
    if (lcp !== null) add('lcp', visit.route, lcp);
  };
  function flush() {
    lastSent = now();
    while (queue.length) send(queue.splice(0, BATCH));
  }
  return {
    /** A screen opened, by its route template. Before any press, a change is the app moving a link on as it loads:
        the load's paint goes with the screen the person lands on. */
    screen(template: string) {
      // the same route again (its search changed) is the same visit
      if (template === shown) return;
      shown = template;
      close(ended);
      ended = visit;
      visit = { route: screenOf(template), since: now(), slowest: 0 };
      if (queue.length && now() - lastSent >= SEND_EVERY_MS) flush();
    },
    /** The largest paint so far, while the first page loads. */
    paint(ms: number) {
      if (!lcpDone) lcp = ms;
    },
    /** The person acted: the first page's largest paint is final. */
    acted() {
      settleLcp();
    },
    /** The first page was hidden before it was drawn: its paint is not the person's wait, and is not sent. */
    unseen() {
      lcpDone = true;
    },
    /** One interaction: its time from input to the next paint, and when it began. */
    interaction(ms: number, began: number) {
      const v = ended && visit && began < visit.since ? ended : visit;
      if (v) v.slowest = Math.max(v.slowest, ms);
    },
    /** The page hides or leaves: everything measured goes now. */
    hidden() {
      settleLcp();
      close(ended);
      ended = null;
      close(visit);
      flush();
    },
    pending: () => queue.length,
  };
}

const supports = (type: string) => typeof PerformanceObserver !== 'undefined' && PerformanceObserver.supportedEntryTypes?.includes(type);

/** Measure this page for as long as it is open (main.tsx). Nothing where the browser measures neither. */
export function startVitals(router: Pick<AnyRouter, 'subscribe' | 'state' | 'routesById'>): void {
  if (!supports('largest-contentful-paint') && !supports('event')) return;
  const vitals = createVitals((timings) => void api.post('/api/v2/web-timings', { timings }, { once: true, keepalive: true }).catch(() => undefined));
  const template = () => {
    const id = router.state.matches.at(-1)?.routeId;
    return (id && (router.routesById as Record<string, { fullPath?: string }>)[id]?.fullPath) || '';
  };
  router.subscribe('onResolved', () => vitals.screen(template()));
  if (supports('largest-contentful-paint')) {
    if (document.visibilityState !== 'visible') vitals.unseen();
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) vitals.paint(e.startTime);
    }).observe({ type: 'largest-contentful-paint', buffered: true });
    const acted = () => vitals.acted();
    addEventListener('keydown', acted, { once: true, capture: true });
    addEventListener('pointerdown', acted, { once: true, capture: true });
  }
  if (supports('event')) {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries() as PerformanceEventTiming[]) if (e.interactionId) vitals.interaction(e.duration, e.startTime);
    }).observe({ type: 'event', buffered: true, durationThreshold: 40 } as PerformanceObserverInit);
  }
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') vitals.hidden();
  });
  addEventListener('pagehide', () => vitals.hidden());
}
