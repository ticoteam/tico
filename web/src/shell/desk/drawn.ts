import { useLocation, useRouterState } from '@tanstack/react-router';
import { decodePart } from '@/lib/decode';

const bare = (path: string) => path.replace(/^\/next(?=\/|$)/, '').replace(/\/$/, '') || '/';
/* the Assistant, Team and a teammate's view: the frame draws them itself, from the address */
const FRAMES = /^\/(team(\/.*)?)?$/;

/** The address of the page that is drawn. A click moves the address at once, but the old page stays until the new one
    is there (router.tsx `defaultPendingMs`), and what stands around it stays with it. */
export function useDrawnPath(): string {
  const path = useLocation({ select: (l) => bare(l.pathname) });
  const drawn = useRouterState({ select: (s) => bare(s.matches.at(-1)?.pathname ?? '/') });
  return FRAMES.test(path) || FRAMES.test(drawn) ? path : drawn;
}

/** Whether the page drawn is still the one being left. An index page's own address ends in a slash and an id's colon may
    be written either way, so both are read the same. */
export function useLeaving(): boolean {
  const drawn = useDrawnPath();
  return useRouterState({ select: (s) => s.status !== 'idle' && decodePart(bare(s.location.pathname)) !== decodePart(drawn) });
}
