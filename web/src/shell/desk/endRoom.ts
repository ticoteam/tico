import { useLayoutEffect, type RefObject } from 'react';
import { readPref, writePref } from '@/prefs';

const ROOM = 'strip-room.v2';
/** A page neither listed below nor opened here before: about a search and two buttons. */
const GUESS = 320;
/** By when a page with buttons has drawn its first, and all of them (their width is noted then for the next opening). */
const FIRST = 1500;
const ALL = 3000;
const FINANCE = '/company/finance';
/** What each page's buttons take there, for its first opening here: 0, every tab that fits shows at once. A list's page
    goes by its `?tab=`. One that changed since is a guess for that opening alone (`settle` notes what it took). */
const TOOK: Readonly<Record<string, number>> = {
  '/alignment': 184,
  '/rules': 326,
  '/rules/links': 0,
  '/permissions': 542,
  '/improve': 0,
  '/library/contacts': 321,
  '/library/files': 321,
  '/library/skills': 325,
  '/library/tools': 112,
  '/company': 0,
  [FINANCE]: 519,
  [`${FINANCE}?tab=pnl`]: 519,
  [`${FINANCE}?tab=balance`]: 265,
  [`${FINANCE}?tab=transactions`]: 169,
  [`${FINANCE}?tab=payables`]: 113,
  [`${FINANCE}?tab=receivables`]: 105,
  [`${FINANCE}?tab=budgets`]: 182,
  [`${FINANCE}?tab=mine`]: 182,
  [`${FINANCE}?tab=cards`]: 0,
  [`${FINANCE}?tab=tax`]: 0,
  [`${FINANCE}?tab=attribution`]: 0,
  [`${FINANCE}?tab=sources`]: 100,
  [`${FINANCE}?tab=access`]: 145,
  '/company/products': 105,
  '/company/risk': 219,
  '/company/risk/disputes': 241,
  '/company/listening': 0,
  '/company/routines': 375,
  '/company/usage': 0,
};
/** The P&L folds its buttons where the page is narrow (money's useNarrow). */
const NARROW = 640;
const FOLDED = 240;
const tookOf = (page: string, width: number) => (width > 0 && width < NARROW && TOOK[page] === TOOK[FINANCE] ? FOLDED : TOOK[page]);

/** The name a page's room is kept by: its own address when it has a room of its own, else its tab in the strip. */
export function roomOf(drawn: string, tab: unknown, open: string | undefined): string | undefined {
  const own = typeof tab === 'string' ? `${drawn}?tab=${tab}` : drawn;
  return own in TOOK ? own : drawn in TOOK ? drawn : open;
}

/** Keeps the room a page's buttons took here last while they load, so the strip's tabs do not go under More as they
    land (desk.css `--room`), and as long as the page is open, so no tab moves again. `page`: roomOf. */
export function useEndRoom(end: RefObject<HTMLElement | null>, page: string | undefined) {
  useLayoutEffect(() => {
    const el = end.current;
    if (!el || !page) return;
    const known = readPref<Record<string, number>>(ROOM, {})[page] ?? tookOf(page, el.parentElement?.clientWidth ?? 0);
    const drop = () => {
      el.style.removeProperty('--room');
      el.removeAttribute('data-room');
    };
    const keep = () => {
      el.style.setProperty('--room', `${known ?? GUESS}px`);
      el.setAttribute('data-room', '');
    };
    if (known !== 0) keep();
    const settle = () => {
      const kept = el.hasAttribute('data-room');
      // measured without the room, which is back before anything is drawn
      drop();
      const width = Math.ceil(el.getBoundingClientRect().width);
      if (kept) keep();
      // still loading: what it has is not known yet
      if (!width && document.querySelector('main [aria-busy="true"]')) return;
      const all = readPref<Record<string, number>>(ROOM, {});
      if (all[page] !== width) writePref(ROOM, { ...all, [page]: width });
    };
    // a page not known, with none yet: the tabs have the room, but what the page has is noted only at the end
    const first = setTimeout(() => {
      if (known === undefined && !el.firstElementChild?.childElementCount) drop();
    }, FIRST);
    const last = setTimeout(settle, ALL);
    // another window size fits the tabs again anyway
    window.addEventListener('resize', drop);
    return () => {
      window.removeEventListener('resize', drop);
      clearTimeout(first);
      clearTimeout(last);
      drop();
    };
  }, [end, page]);
}
