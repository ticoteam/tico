import type { AnyRouter } from '@tanstack/react-router';
import { FROM_LIST, FROM_NEEDS_YOU, OVER_PAGE } from './places';
import { coldOf, messageOfHash, openOf, withOpen, type TaskWords } from './taskAddress';

/* A task opens over the page you are on (plan: the task modal). Every way in goes through `router.navigate` (a link, a
   card, an action, Tico's open): one to a task's own address (`/task/<n>`, `/tasks/<p>/<n>/<tab>`) opens it over this
   page instead, so its links stay its own (a new tab, a copied link, a cold load: its route opens it over its board).
   Moving to another task while one is open replaces it, so one Back closes it; so does any change to its words (its
   tab, a file, its list), which keeps the mark on the step that opened it. The list it opens with is the one its
   link was clicked in (`data-list` on the list: a board's pipeline, an agent's id, empty for Needs you); clicked
   anywhere else, the list already open, else Needs you. */

let clickedList: string | undefined;
let forget: ReturnType<typeof setTimeout> | undefined;

/** Hear which list each click is in, for the navigation it starts (heard first, forgotten once it is done). */
const hearing = new WeakSet<Document>();
export function hearListClicks(doc: Document = document): void {
  if (hearing.has(doc)) return;
  hearing.add(doc);
  doc.addEventListener(
    'click',
    (e) => {
      const at = e.target instanceof Element ? e.target.closest('[data-list]') : null;
      clickedList = at ? (at.getAttribute('data-list') ?? '') : undefined;
      // forgotten once this click is done, even one whose handler stops it on its way: a press's own navigation reads
      // it while the click is dispatched (a microtask would run between listeners, before the row's own handler)
      // (one forgetting at a time: each click's replaces the last's)
      clearTimeout(forget);
      forget = setTimeout(() => (clickedList = undefined));
    },
    true,
  );
  doc.defaultView?.addEventListener('click', () => (clickedList = undefined));
}

/** The words a task's code reads as its own search (`ask`, `v`, `session`): the open task's, its tab in its path. */
const plainWords = ({ tab: _, ...rest }: TaskWords): Record<string, unknown> => rest;

type Navigate = AnyRouter['navigate'];
type Opts = Parameters<Navigate>[0] & { search?: unknown; href?: string; replace?: boolean };

/** `r.navigate`, opening a task's address over the page it is on. `oldTask` says a hash is an old app address naming a
    task (`#/task/12`, oldAddress/map's opensTask): the way here, not the page's anchor, so it is not kept. */
const opening = new WeakSet<AnyRouter>();
export function openTasksOver(r: AnyRouter, oldTask: (hash: string) => boolean = () => false): void {
  if (opening.has(r)) return;
  opening.add(r);
  const go: Navigate = r.navigate;
  r.navigate = ((opts: Opts) => {
    const here = r.latestLocation;
    if (!opts || opts.reloadDocument || (opts.href && /^[a-z][a-z\d+.-]*:/i.test(opts.href)) || coldOf(here.pathname)) return go(opts);
    let to;
    try {
      to = r.buildLocation(opts as never);
    } catch {
      return go(opts);
    }
    const open = openOf(here.search as Record<string, unknown>);
    const was = here.state as unknown as Record<string, unknown> | undefined;
    const over = (): boolean => !!was?.[OVER_PAGE];
    const given = opts.state as Record<string, unknown> | undefined;
    // From a list: pressed in any list (`data-list`), the next row an answer opens (it says so in its state), a search
    // hit (`list: 'search:…'`), or the same task changing its own tab/file/list while already opened from a list.
    // Another task by a link on it (a related task) or a link elsewhere on the page: not.
    const fromList = (task: string, list: string | undefined, viaWords: boolean): boolean => {
      if (clickedList !== undefined || given?.[FROM_LIST] === true || given?.[FROM_NEEDS_YOU] === true) return true;
      if (viaWords && list?.startsWith('search:') && (!open || open.task !== task || open.list !== list)) return true;
      return clickedList === undefined && !!open && open.task === task && !!(was?.[FROM_LIST] || was?.[FROM_NEEDS_YOU]);
    };
    // From Needs you: pressed in its list, the next row an answer opens (it says so in its state), or the same task opened
    // from it (a tab, a file) while Needs you stays its list. Another task by a link on it (a related task), a board's
    // list, a search's or a teammate's: not.
    const fromNeedsYou = (task: string, list: string | undefined): boolean => {
      if (list) return false;
      if (clickedList === '' || given?.[FROM_NEEDS_YOU] === true) return true;
      return clickedList === undefined && !!open && open.task === task && !!was?.[FROM_NEEDS_YOU];
    };
    if (!coldOf(to.pathname)) {
      // a task over this page, by its words in this page's address (a list switched, a file closed, a search hit):
      // the one history path an opened task takes, its step's mark and the page's hash kept, another task in its place
      const next = to.pathname === here.pathname ? openOf(to.search as Record<string, unknown>) : null;
      if (!next) return go(opts);
      // a link to one message of the open task (`#msg-<id>`) is that task's alone: another task opened in its place
      // leaves it
      const stale = !!messageOfHash(here.hash) && next.task !== open?.task;
      return go({
        ...opts,
        hash: opts.hash ?? (stale ? undefined : true),
        // the page stays where it was scrolled, its anchor too
        hashScrollIntoView: false,
        replace: !!open || !!opts.replace,
        state: {
          ...(typeof opts.state === 'object' && opts.state),
          [OVER_PAGE]: open ? over() : !opts.replace,
          [FROM_LIST]: fromList(next.task, next.list, true),
          [FROM_NEEDS_YOU]: fromNeedsYou(next.task, next.list),
        },
        resetScroll: false,
      } as never);
    }
    // the task's own code writes its words as its old address had them: read against the open task's, never the page's
    const plain = open ? plainWords(open.words) : {};
    const own = typeof opts.search === 'function' ? (opts.search as (p: unknown) => unknown)(plain) : opts.search === true ? plain : undefined;
    if (own !== undefined) to = r.buildLocation({ ...(opts as object), search: own } as never);
    const cold = coldOf(to.pathname, to.search as Record<string, unknown>)!;
    const list = clickedList !== undefined ? clickedList || undefined : open?.list;
    return go({
      to: here.pathname,
      search: withOpen(here.search as Record<string, unknown>, { task: cold.task, list, words: cold.words }),
      // the page's hash stays, unless the link names one of the task's messages (`#msg-<id>`), which its Comments open
      // on; one an earlier task's link left goes, and so does an old app address naming a task (`#/task/12`) that
      // brought it here
      hash: messageOfHash(to.hash) ? to.hash : messageOfHash(here.hash) || oldTask(`#${here.hash}`) ? undefined : here.hash || undefined,
      hashScrollIntoView: false,
      replace: !!open || !!opts.replace,
      // the step that opened it over the page: closing steps back to it (lib closeTask); kept as tasks replace it. The
      // link's own marks stay with it (the task's code reads them back).
      state: {
        ...(typeof opts.state === 'object' && opts.state),
        [OVER_PAGE]: open ? over() : !opts.replace,
        [FROM_LIST]: fromList(cold.task, list, false),
        [FROM_NEEDS_YOU]: fromNeedsYou(cold.task, list),
      },
      resetScroll: false,
    } as never);
  }) as Navigate;
}
