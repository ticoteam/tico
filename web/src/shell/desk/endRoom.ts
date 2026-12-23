import { useLayoutEffect, type RefObject } from 'react';
import { readPref, writePref } from '@/prefs';

const ROOM = 'strip-room.v1';
/** A page never opened here: about a search and two buttons. */
const GUESS = 320;
/** By when a page with buttons has drawn its first, and all of them. */
const FIRST = 1500;
const ALL = 3000;
/** The pages with no buttons of their own there: every tab that fits shows at once. */
export const BARE = new Set(['/company', '/company/usage', '/improve', '/rules/links']);

/** Keeps the room a page's buttons took here last while they load, so the strip's tabs do not go under More as they
    land (desk.css `--room`). */
export function useEndRoom(end: RefObject<HTMLElement | null>, page: string | undefined) {
  useLayoutEffect(() => {
    const el = end.current;
    if (!el || !page || BARE.has(page)) return;
    const known = readPref<Record<string, number>>(ROOM, {})[page];
    const drop = () => {
      el.style.removeProperty('--room');
      el.removeAttribute('data-room');
    };
    el.style.setProperty('--room', `${known ?? GUESS}px`);
    el.setAttribute('data-room', '');
    const settle = () => {
      drop();
      const width = Math.ceil(el.getBoundingClientRect().width);
      const all = readPref<Record<string, number>>(ROOM, {});
      if (all[page] !== width) writePref(ROOM, { ...all, [page]: width });
    };
    // none yet: the tabs have the room, but what the page has is noted only at the end
    const first = setTimeout(() => {
      if (!el.firstElementChild?.childElementCount) drop();
    }, FIRST);
    const last = setTimeout(settle, ALL);
    return () => {
      clearTimeout(first);
      clearTimeout(last);
      drop();
    };
  }, [end, page]);
}
